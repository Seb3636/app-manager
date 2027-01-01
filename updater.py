#!/usr/bin/env python3
"""Hält Apps auf LineageOS-Geräten per ADB aktuell (F-Droid-Repos und GitHub-Releases)."""

import argparse
import datetime as dt
import gzip
import hashlib
import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

log = logging.getLogger("app-manager")

DAY = 86400
SIGNER_RETRY = 30 * DAY  # App ist mit einem anderen Schlüssel signiert
FAILURE_RETRY = 7 * DAY  # Gerät hat genau diese APK abgelehnt


class DeviceError(Exception):
    """Gerät nicht erreichbar; später erneut versuchen."""


class InstallError(Exception):
    """Android hat die APK abgelehnt."""


# --- Konfiguration -----------------------------------------------------------


@dataclass
class Config:
    devices: list
    repos: list
    github: list
    exclude: set
    include: set
    schedule: str
    retry_minutes: int
    run_on_start: bool
    dry_run: bool


def load_config(path):
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    known = set(Config.__dataclass_fields__)
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"Unbekannte Einträge: {', '.join(sorted(map(str, unknown)))}")

    devices = raw.get("devices") or []
    if not devices:
        raise ValueError("Unter 'devices' ist kein Gerät eingetragen")
    for device in devices:
        if not isinstance(device, dict) or not device.get("name") or not device.get("address"):
            raise ValueError("Jedes Gerät braucht 'name' und 'address'")
        if ":" not in device["address"]:
            device["address"] += ":5555"
    if len({d["name"] for d in devices}) != len(devices):
        raise ValueError("Gerätenamen müssen eindeutig sein")

    github = raw.get("github") or []
    for app in github:
        if not isinstance(app, dict) or not app.get("package") or not app.get("repo"):
            raise ValueError("Jeder GitHub-Eintrag braucht 'package' und 'repo'")
        re.compile(app.get("asset", ""))

    # YAML 1.1 liest ein unquotiertes 04:00 als Text, 14:00 aber als Zahl (840).
    schedule = raw.get("schedule", "04:00")
    if isinstance(schedule, int):
        schedule = f"{schedule // 60:02d}:{schedule % 60:02d}"
    dt.datetime.strptime(schedule, "%H:%M")

    retry_minutes = int(raw.get("retry_minutes", 30))
    if retry_minutes < 1:
        raise ValueError("'retry_minutes' muss mindestens 1 sein")

    return Config(
        devices=devices,
        repos=[url.rstrip("/") for url in raw.get("repos") or []],
        github=github,
        exclude=set(raw.get("exclude") or []),
        include=set(raw.get("include") or []),
        schedule=schedule,
        retry_minutes=retry_minutes,
        run_on_start=bool(raw.get("run_on_start", True)),
        dry_run=bool(raw.get("dry_run", False)),
    )


# --- Dateien und Downloads ---------------------------------------------------


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def open_url(url, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": "app-manager", **(headers or {})})
    return urllib.request.urlopen(request, timeout=60)


def download(url, target, sha256=None):
    digest = hashlib.sha256()
    # Die Indizes sind groß; komprimiert ist es nur ein Bruchteil.
    with open_url(url, {"Accept-Encoding": "gzip"}) as response, open(target, "wb") as out:
        zipped = response.headers.get("Content-Encoding") == "gzip"
        source = gzip.GzipFile(fileobj=response) if zipped else response
        while chunk := source.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if sha256 and digest.hexdigest() != sha256:
        raise ValueError(f"Prüfsumme stimmt nicht: {url}")


# --- Quellen -----------------------------------------------------------------


@dataclass
class Candidate:
    package: str
    version_code: int
    version_name: str
    url: str
    signer: str  # Kennung des Signaturschlüssels bzw. der Quelle
    sha256: str = ""
    min_sdk: int = 0
    max_sdk: int = 0
    abis: list = field(default_factory=list)

    @property
    def key(self):
        return self.sha256 or self.url

    def fits(self, device):
        return (
            self.min_sdk <= device.sdk
            and (not self.max_sdk or device.sdk <= self.max_sdk)
            and (not self.abis or bool(set(self.abis) & set(device.abis)))
        )


def parse_index(repo, index):
    """Index v2 auf das Nötige eindampfen: {Paketname: [Candidate als dict]}"""
    apps = {}
    for package, data in index.get("packages", {}).items():
        for version in data.get("versions", {}).values():
            file, manifest = version["file"], version["manifest"]
            # releaseChannels ist nur bei Beta-Versionen gesetzt.
            if version.get("releaseChannels") or not file["name"].endswith(".apk"):
                continue
            sdk = manifest.get("usesSdk") or {}
            signers = (manifest.get("signer") or {}).get("sha256") or [repo]
            apps.setdefault(package, []).append(
                {
                    "package": package,
                    "version_code": manifest["versionCode"],
                    "version_name": manifest.get("versionName", "?"),
                    "url": repo + urllib.parse.quote(file["name"]),
                    "signer": signers[0],
                    "sha256": file["sha256"],
                    "min_sdk": sdk.get("minSdkVersion", 0),
                    "max_sdk": manifest.get("maxSdkVersion") or 0,
                    "abis": manifest.get("nativecode") or [],
                }
            )
    return apps


def load_repo(repo, cache_dir):
    with open_url(f"{repo}/entry.jar") as response:
        jar = zipfile.ZipFile(io.BytesIO(response.read()))
    entry = json.loads(jar.read("entry.json"))["index"]

    cache_file = cache_dir / (hashlib.sha256(repo.encode()).hexdigest()[:16] + ".json")
    cached = read_json(cache_file, {})
    if cached.get("sha256") != entry["sha256"]:
        log.info("Lade Index von %s", repo)
        with tempfile.NamedTemporaryFile(dir=cache_dir) as tmp:
            download(repo + entry["name"], tmp.name, entry["sha256"])
            with open(tmp.name, encoding="utf-8") as index:
                apps = parse_index(repo, json.load(index))
        cached = {"sha256": entry["sha256"], "apps": apps}
        write_json(cache_file, cached)
    return cached["apps"]


ABI_PATTERNS = {
    "arm64-v8a": r"arm64|aarch64|v8a",
    "armeabi-v7a": r"armeabi|armv7|v7a|arm32",
    "x86_64": r"x86[_-]64|x64|amd64",
    "x86": r"x86(?![_-]64)|i[36]86",
}


def choose_asset(assets, pattern, device_abis):
    """Passende APK eines Releases: zuerst Geräte-ABI, sonst ohne ABI im Namen."""
    apks = [
        a for a in assets
        if a["name"].lower().endswith(".apk") and re.search(pattern, a["name"], re.I)
    ]
    for abi in device_abis:
        for asset in apks:
            if abi in ABI_PATTERNS and re.search(ABI_PATTERNS[abi], asset["name"], re.I):
                return asset
    for asset in apks:
        if not any(re.search(p, asset["name"], re.I) for p in ABI_PATTERNS.values()):
            return asset
    return None


def inspect_apk(path):
    result = subprocess.run(
        ["aapt", "dump", "badging", str(path)], capture_output=True, text=True, errors="replace"
    )
    found = re.search(
        r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", result.stdout, re.M
    )
    if not found:
        raise ValueError(f"APK nicht lesbar: {result.stderr.strip()}")
    sdk = re.search(r"^sdkVersion:'(\d+)'", result.stdout, re.M)
    native = re.search(r"^native-code: (.*)$", result.stdout, re.M)
    return {
        "package": found[1],
        "version_code": int(found[2]),
        "version_name": found[3],
        "min_sdk": int(sdk[1]) if sdk else 0,
        "abis": re.findall(r"'([^']+)'", native[1]) if native else [],
    }


class Sources:
    def __init__(self, config, data_dir):
        self.cache_dir = data_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.github_apps = {app["package"]: app for app in config.github}
        self.github_api = os.environ.get("GITHUB_API", "https://api.github.com")
        self.releases = {}
        self.repos = []
        self.complete = True
        for repo in config.repos:
            try:
                self.repos.append(load_repo(repo, self.cache_dir))
            except Exception as error:
                self.complete = False
                log.error("Repo %s nicht lesbar: %s", repo, error)

    def covers(self, package):
        return package in self.github_apps or any(package in repo for repo in self.repos)

    def candidates(self, package, device):
        if package in self.github_apps:
            candidate = self._github(self.github_apps[package], device)
            return [candidate] if candidate else []
        return [Candidate(**c) for repo in self.repos for c in repo.get(package, [])]

    def _release(self, app):
        key = (app["repo"], bool(app.get("prerelease")))
        if key not in self.releases:
            headers = {"Accept": "application/vnd.github+json"}
            if token := os.environ.get("GITHUB_TOKEN"):
                headers["Authorization"] = f"Bearer {token}"
            # /releases/latest liefert nie Vorabversionen.
            suffix = "?per_page=1" if key[1] else "/latest"
            with open_url(f"{self.github_api}/repos/{key[0]}/releases{suffix}", headers) as response:
                data = json.load(response)
            self.releases[key] = (data or [{}])[0] if isinstance(data, list) else data
        return self.releases[key]

    def _github(self, app, device):
        asset = choose_asset(self._release(app).get("assets", []), app.get("asset", ""), device.abis)
        if not asset:
            log.warning("%s: keine passende APK im Release von %s", app["package"], app["repo"])
            return None
        digest = asset.get("digest") or ""
        sha256 = digest.removeprefix("sha256:") if digest.startswith("sha256:") else ""

        # Der Tag verrät den versionCode nicht; die APK wird einmal geladen und gelesen.
        cache_file = self.cache_dir / "github.json"
        cache = read_json(cache_file, {})
        key = f"{asset['id']}:{asset.get('updated_at')}"
        if key not in cache:
            with tempfile.NamedTemporaryFile(dir=self.cache_dir, suffix=".apk") as tmp:
                download(asset["browser_download_url"], tmp.name, sha256)
                cache[key] = inspect_apk(tmp.name)
            write_json(cache_file, cache)
        info = cache[key]
        if info["package"] != app["package"]:
            raise ValueError(f"{asset['name']} enthält {info['package']}, nicht {app['package']}")
        return Candidate(
            **info, url=asset["browser_download_url"], signer=f"github:{app['repo']}", sha256=sha256
        )


# --- Geräte ------------------------------------------------------------------


def adb(*args, timeout=60):
    try:
        return subprocess.run(
            ["adb", *args], capture_output=True, text=True, errors="replace", timeout=timeout
        )
    except subprocess.TimeoutExpired as error:
        raise DeviceError(f"Zeitüberschreitung bei adb {args[0]}") from error


class Device:
    def __init__(self, name, address):
        self.name = name
        self.address = address
        adb("disconnect", address)  # räumt hängende Verbindungen weg
        connect = adb("connect", address)
        state = self._adb("get-state")
        if state.stdout.strip() != "device":
            detail = (state.stderr.strip() or connect.stdout.strip()).splitlines()
            if any("unauthorized" in line for line in detail):
                raise DeviceError("nicht freigegeben, bitte USB-Debugging am Gerät bestätigen")
            raise DeviceError(detail[0] if detail else "nicht erreichbar")
        self.sdk = int(self.shell("getprop", "ro.build.version.sdk"))
        self.abis = self.shell("getprop", "ro.product.cpu.abilist").split(",")

    def _adb(self, *args, **kwargs):
        return adb("-s", self.address, *args, **kwargs)

    def shell(self, *args):
        result = self._adb("shell", *args)
        if result.returncode:
            raise DeviceError((result.stderr or result.stdout).strip() or "adb shell fehlgeschlagen")
        return result.stdout.strip()

    def packages(self, include=()):
        """Selbst installierte Apps plus ausdrücklich genannte System-Apps."""

        def query(*flags):
            output = self.shell("pm", "list", "packages", "--user", "0", "--show-versioncode", *flags)
            return {p: int(v) for p, v in re.findall(r"^package:(\S+) versionCode:(\d+)", output, re.M)}

        packages = query("-3")
        if include:
            packages |= {p: v for p, v in query().items() if p in include}
        return packages

    def install(self, apk):
        result = self._adb("install", "-r", str(apk), timeout=900)
        output = result.stdout + result.stderr
        if result.returncode == 0 and "Success" in output:
            return
        if failure := re.search(r"INSTALL_[A-Z_]+[^\]\n]*", output):
            raise InstallError(failure[0])
        raise DeviceError(output.strip() or "adb install fehlgeschlagen")


# --- Ablauf ------------------------------------------------------------------


class Failures:
    """Merkt sich abgelehnte APKs, damit sie nicht jede Nacht neu geladen werden."""

    def __init__(self, path):
        self.path = path
        now = time.time()
        self.until = {k: t for k, t in read_json(path, {}).items() if t > now}

    def blocked(self, device, candidate):
        prefix = f"{device.name}|{candidate.package}|"
        return prefix + candidate.signer in self.until or prefix + candidate.key in self.until

    def add(self, device, candidate, message):
        if "INSUFFICIENT_STORAGE" in message:
            return
        wrong_signer = "UPDATE_INCOMPATIBLE" in message
        key = candidate.signer if wrong_signer else candidate.key
        retry = SIGNER_RETRY if wrong_signer else FAILURE_RETRY
        self.until[f"{device.name}|{candidate.package}|{key}"] = time.time() + retry
        write_json(self.path, self.until)


def best_per_signer(candidates, installed, device):
    """Neueste passende Version je Signaturschlüssel, neueste zuerst."""
    best = {}
    # Bei gleichem versionCode gewinnt die vom Gerät bevorzugte ABI.
    def rank(c):
        abi = next((i for i, a in enumerate(device.abis) if a in c.abis), len(device.abis))
        return -c.version_code, abi

    for candidate in sorted(candidates, key=rank):
        if candidate.version_code > installed and candidate.fits(device):
            best.setdefault(candidate.signer, candidate)
    return list(best.values())


def update_app(device, package, installed, sources, failures, data_dir, dry_run):
    """Liefert 'updated', 'failed' oder None (nichts zu tun)."""
    candidates = [
        c for c in best_per_signer(sources.candidates(package, device), installed, device)
        if not failures.blocked(device, c)
    ]
    for candidate in candidates:
        label = f"{package} {installed} -> {candidate.version_code} ({candidate.version_name})"
        if dry_run:
            log.info("[%s] Update verfügbar: %s", device.name, label)
            return None
        with tempfile.NamedTemporaryFile(dir=data_dir / "cache", suffix=".apk") as tmp:
            download(candidate.url, tmp.name, candidate.sha256)
            try:
                device.install(tmp.name)
            except InstallError as error:
                failures.add(device, candidate, str(error))
                log.warning("[%s] %s abgelehnt: %s", device.name, label, error)
                continue  # eventuell passt die Signatur einer anderen Quelle
        log.info("[%s] Aktualisiert: %s", device.name, label)
        return "updated"
    return "failed" if candidates else None


def update_device(entry, config, sources, failures, data_dir):
    """Liefert True, wenn das Gerät vollständig abgearbeitet wurde."""
    name = entry["name"]
    counts = {"updated": 0, "failed": 0}
    complete = sources.complete
    try:
        device = Device(name, entry["address"])
        packages = device.packages(config.include)
        for package in sorted(set(packages) - config.exclude):
            try:
                result = update_app(
                    device, package, packages[package], sources, failures, data_dir, config.dry_run
                )
            except DeviceError:
                raise
            except Exception as error:
                log.error("[%s] %s: %s", name, package, error)
                result, complete = "failed", False
            if result:
                counts[result] += 1
    except DeviceError as error:
        log.warning("[%s] %s", name, error)
        return False
    uncovered = sorted(p for p in packages if p not in config.exclude and not sources.covers(p))
    if uncovered and sources.complete:
        log.info("[%s] Ohne Quelle: %s", name, ", ".join(uncovered))
    log.info(
        "[%s] Fertig: %d Apps geprüft, %d aktualisiert, %d fehlgeschlagen",
        name, len(packages), counts["updated"], counts["failed"],
    )
    return complete


def run(config, data_dir, devices):
    """Ein Durchlauf; liefert die Geräte, die noch einmal versucht werden müssen."""
    sources = Sources(config, data_dir)
    failures = Failures(data_dir / "failures.json")
    return [d for d in devices if not update_device(d, config, sources, failures, data_dir)]


def next_run(schedule, now):
    hour, minute = map(int, schedule.split(":"))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target if target > now else target + dt.timedelta(days=1)


def serve(config, data_dir):
    pending = config.devices if config.run_on_start else []
    while True:
        # Vor dem Lauf berechnen, damit ein langer Lauf den nächsten Termin nicht verschluckt.
        due = next_run(config.schedule, dt.datetime.now())
        while True:
            if pending:
                pending = run(config, data_dir, pending)
            now = dt.datetime.now()
            if now >= due:
                break
            wake = due
            if pending:
                wake = min(due, now + dt.timedelta(minutes=config.retry_minutes))
                log.info("Neuer Versuch um %s: %s", f"{wake:%H:%M}", ", ".join(d["name"] for d in pending))
            else:
                log.info("Nächster Lauf: %s", f"{due:%d.%m.%Y %H:%M}")
            while (left := (wake - dt.datetime.now()).total_seconds()) > 0:
                time.sleep(min(left, 60))
        pending = config.devices


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="einmal ausführen und beenden")
    parser.add_argument("--dry-run", action="store_true", help="Updates nur anzeigen")
    parser.add_argument("--config", default=os.environ.get("CONFIG", "/config/config.yml"))
    parser.add_argument("--data", default=os.environ.get("DATA", "/data"), type=Path)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    try:
        config = load_config(args.config)
    except (OSError, ValueError, TypeError, re.error, yaml.YAMLError) as error:
        sys.exit(f"Konfiguration {args.config} ungültig: {error}")
    config.dry_run |= args.dry_run

    if args.once:
        sys.exit(1 if run(config, args.data, config.devices) else 0)
    serve(config, args.data)


if __name__ == "__main__":
    main()
