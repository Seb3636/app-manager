"""Quellen (F-Droid-Repos, GitHub-Releases) und Geräte (ADB)."""

import gzip
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("app-manager")


class DeviceError(Exception):
    """Gerät nicht erreichbar; später erneut versuchen."""


class InstallError(Exception):
    """Android hat die APK abgelehnt."""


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


def app_name(metadata):
    names = (metadata or {}).get("name") or {}
    return names.get("de") or names.get("de-DE") or names.get("en-US") or next(iter(names.values()), "")


def parse_index(repo, index):
    """Index v2 auf das Nötige eindampfen: {Paketname: {name, versions: [Candidate als dict]}}"""
    apps = {}
    for package, data in index.get("packages", {}).items():
        versions = []
        for version in data.get("versions", {}).values():
            file, manifest = version["file"], version["manifest"]
            # releaseChannels ist nur bei Beta-Versionen gesetzt.
            if version.get("releaseChannels") or not file["name"].endswith(".apk"):
                continue
            sdk = manifest.get("usesSdk") or {}
            signers = (manifest.get("signer") or {}).get("sha256") or [repo]
            versions.append(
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
        if versions:
            apps[package] = {"name": app_name(data.get("metadata")), "versions": versions}
    return apps


CACHE_FORMAT = 2  # erhöhen, wenn parse_index etwas anderes liefert


def load_repo(repo, cache_dir):
    with open_url(f"{repo}/entry.jar") as response:
        jar = zipfile.ZipFile(io.BytesIO(response.read()))
    entry = json.loads(jar.read("entry.json"))["index"]

    cache_file = cache_dir / (hashlib.sha256(repo.encode()).hexdigest()[:16] + ".json")
    cached = read_json(cache_file, {})
    if (cached.get("format"), cached.get("sha256")) != (CACHE_FORMAT, entry["sha256"]):
        log.info("Lade Index von %s", repo)
        with tempfile.NamedTemporaryFile(dir=cache_dir) as tmp:
            download(repo + entry["name"], tmp.name, entry["sha256"])
            with open(tmp.name, encoding="utf-8") as index:
                apps = parse_index(repo, json.load(index))
        cached = {"format": CACHE_FORMAT, "sha256": entry["sha256"], "apps": apps}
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


def aapt_badging(path):
    result = subprocess.run(
        ["aapt", "dump", "badging", str(path)], capture_output=True, text=True, errors="replace"
    )
    # Der Rückgabewert taugt nicht: aapt meldet auch bei brauchbarer Ausgabe manchmal Fehler.
    if not re.search(r"^package: name='[^']+' versionCode='\d+' versionName='", result.stdout, re.M):
        raise ValueError("Die Datei ist keine lesbare APK")
    return result.stdout


def inspect_apk(path):
    badging = aapt_badging(path)
    found = re.search(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", badging, re.M)
    sdk = re.search(r"^sdkVersion:'(\d+)'", badging, re.M)
    native = re.search(r"^native-code: (.*)$", badging, re.M)
    return {
        "package": found[1],
        "version_code": int(found[2]),
        "version_name": found[3],
        "min_sdk": int(sdk[1]) if sdk else 0,
        "abis": re.findall(r"'([^']+)'", native[1]) if native else [],
    }


class Sources:
    def __init__(self, repos, github, data_dir, own=None):
        self.cache_dir = data_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.github_apps = {app["package"]: app for app in github}
        self.github_api = os.environ.get("GITHUB_API", "https://api.github.com")
        self.releases = {}
        self.repos = [own] if own else []
        self.errors = {}
        for repo in repos:
            try:
                self.repos.append(load_repo(repo, self.cache_dir))
            except Exception as error:
                self.errors[repo] = str(error)
                log.error("Repo %s nicht lesbar: %s", repo, error)

    def covers(self, package):
        return package in self.github_apps or any(package in repo for repo in self.repos)

    def name(self, package):
        return next((r[package]["name"] for r in self.repos if package in r and r[package]["name"]), "")

    def version_name(self, package, code):
        for repo in self.repos:
            for version in repo.get(package, {}).get("versions", []):
                if version["version_code"] == code:
                    return version["version_name"]
        return ""

    def candidates(self, package, device):
        if package in self.github_apps:
            return [self._github(self.github_apps[package], device)]
        return [Candidate(**c) for repo in self.repos
                for c in repo.get(package, {}).get("versions", [])]

    def release(self, app):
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
        asset = choose_asset(self.release(app).get("assets", []), app.get("asset", ""), device.abis)
        if not asset:
            raise ValueError(f"Keine passende APK im Release von {app['repo']}")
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
                raise DeviceError("Nicht freigegeben, bitte USB-Debugging am Gerät bestätigen")
            if not detail or any("not found" in line for line in detail):
                raise DeviceError(f"Keine Verbindung zu {address}")
            raise DeviceError(detail[0])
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


# --- Kopplung ----------------------------------------------------------------


def _adb_ok(*args, expect=None):
    result = adb(*args)
    output = (result.stdout + result.stderr).strip()
    if result.returncode or (expect and not re.search(expect, output)):
        raise DeviceError(output or f"adb {args[0]} fehlgeschlagen")
    return output


def pair(host, pair_port, code, connect_port):
    """Koppelt per WLAN-Debugging und setzt den festen ADB-Port 5555."""
    target = f"{host}:{connect_port}"
    _adb_ok("pair", f"{host}:{pair_port}", code, expect="Successfully paired")
    _adb_ok("connect", target, expect=r"^(already )?connected to")
    _adb_ok("-s", target, "root", expect=r"restarting adbd as root|already running as root")
    # adbd startet neu, die Verbindung bricht dabei ab.
    for _ in range(10):
        time.sleep(1)
        adb("connect", target)
        if adb("-s", target, "shell", "id", "-u").stdout.strip() == "0":
            break
    else:
        raise DeviceError("Nach 'adb root' keine Root-Verbindung. Ist 'Rooted debugging' eingeschaltet?")
    _adb_ok("-s", target, "shell", "setprop", "persist.adb.tcp.port", "5555")
    if adb("-s", target, "shell", "getprop", "persist.adb.tcp.port").stdout.strip() != "5555":
        raise DeviceError("Der feste Port ließ sich nicht setzen")
    adb("-s", target, "reboot")
