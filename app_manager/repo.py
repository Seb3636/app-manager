"""Eigene F-Droid-Paketquelle (Index v2): signierter Index über hochgeladene und GitHub-APKs."""

import base64
import hashlib
import json
import logging
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from .core import aapt_badging, download, parse_index, read_json, write_json
from .settings import PACKAGE

log = logging.getLogger("app-manager")

MAX_ICON = 2 << 20


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _openssl(*args, data=None):
    result = subprocess.run(["openssl", *args], input=data, capture_output=True)
    if result.returncode:
        raise RuntimeError(f"openssl {args[0]}: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


# --- APK lesen ---------------------------------------------------------------


def _chunks(data):
    """Zerlegt eine Folge von Blöcken mit vorangestellter 32-Bit-Länge."""
    while data:
        size = struct.unpack_from("<I", data)[0]
        yield data[4:4 + size]
        data = data[4 + size:]


def _signing_block(path):
    """APK Signing Block (Signaturschema v2/v3) als {ID: Inhalt}."""
    with zipfile.ZipFile(path) as apk:
        directory = apk.start_dir
    with open(path, "rb") as file:
        file.seek(max(0, directory - 24))
        footer = file.read(24)
        if footer[8:] != b"APK Sig Block 42":
            return {}
        size = struct.unpack("<Q", footer[:8])[0]
        if not 24 <= size <= directory - 8:
            return {}
        file.seek(directory - size)
        data = file.read(size - 24)
    pairs = {}
    while len(data) >= 12:
        length, key = struct.unpack_from("<QI", data)
        pairs[key] = data[12:8 + length]
        data = data[8 + length:]
    return pairs


def signers(path):
    """SHA-256-Fingerabdrücke der Signaturzertifikate, wie Android sie vergleicht."""
    block = _signing_block(path)
    for scheme in (0xF05368C0, 0x7109871A):  # v3, v2
        if scheme in block:
            result = []
            for signer in _chunks(next(_chunks(block[scheme]))):
                signed_data = next(_chunks(signer))
                _digests, certificates = list(_chunks(signed_data[:_prefix(signed_data, 2)]))
                result.append(_sha256(next(_chunks(certificates))))
            return result
    with zipfile.ZipFile(path) as apk:
        names = [n for n in apk.namelist() if re.fullmatch(r"META-INF/[^/]+\.(RSA|DSA|EC)", n)]
        pems = [_openssl("pkcs7", "-inform", "DER", "-print_certs", data=apk.read(n)) for n in names]
    found = [re.search(rb"-----BEGIN CERTIFICATE-----(.+?)-----END", pem, re.S) for pem in pems]
    result = [_sha256(base64.b64decode(m[1])) for m in found if m]
    if not result:
        raise ValueError("Die APK ist nicht signiert")
    return result


def _prefix(data, count):
    """Länge der ersten count Blöcke; dahinter folgen je nach Schema andere Felder."""
    position = 0
    for _ in range(count):
        position += 4 + struct.unpack_from("<I", data, position)[0]
    return position


def _bitmap_icon(path, icons):
    """Größtes PNG/WebP. Adaptive Icons sind XML; daneben liegt oft ein gleichnamiges Bitmap."""
    stems = {re.escape(Path(icon).stem) for icon in icons}
    if not stems:
        return None
    with zipfile.ZipFile(path) as apk:
        bitmaps = [
            i for i in apk.infolist()
            if Path(i.filename).suffix in (".png", ".webp") and i.file_size <= MAX_ICON
            and (i.filename in icons or re.fullmatch(rf"res/(mipmap|drawable)[^/]*/({'|'.join(stems)})\.\w+", i.filename))
        ]
    return max(bitmaps, key=lambda i: i.file_size).filename if bitmaps else None


def read_apk(path):
    """Alles, was der Index über eine APK wissen muss."""
    badging = aapt_badging(path)

    def find(pattern, default=""):
        match = re.search(pattern, badging, re.M)
        return match[1] if match else default

    package = find(r"^package: name='([^']+)'")
    if not re.fullmatch(PACKAGE, package):
        raise ValueError("Die APK hat keinen gültigen Paketnamen")
    min_sdk = int(find(r"^sdkVersion:'(\d+)'", "1"))
    sdk = {"minSdkVersion": min_sdk, "targetSdkVersion": int(find(r"^targetSdkVersion:'(\d+)'", min_sdk))}
    permissions = [
        {"name": name} | ({"maxSdkVersion": int(limit)} if limit else {})
        for name, limit in re.findall(r"^uses-permission: name='([^']+)'(?: maxSdkVersion='(\d+)')?", badging, re.M)
    ]
    fingerprints = signers(path)
    manifest = {
        "versionName": find(r"^package: .*? versionName='([^']*)'") or find(r"^package: .*? versionCode='(\d+)'"),
        "versionCode": int(find(r"^package: .*? versionCode='(\d+)'", "0")),
        "usesSdk": sdk,
        "signer": {"sha256": fingerprints} | ({"hasMultipleSigners": True} if len(fingerprints) > 1 else {}),
        "usesPermission": permissions,
    }
    if limit := find(r"^maxSdkVersion:'(\d+)'"):
        manifest["maxSdkVersion"] = int(limit)
    if native := find(r"^native-code: (.*)$"):
        manifest["nativecode"] = sorted(re.findall(r"'([^']+)'", native))
    return {
        "package": package,
        "name": find(r"^application-label-de:'(.+)'") or find(r"^application-label:'(.+)'") or package,
        "manifest": manifest,
        "icon": _bitmap_icon(path, re.findall(r"^application-icon-\d+:'([^']+)'", badging, re.M)),
    }


# --- Signierter Index --------------------------------------------------------


def _b64_sha256(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def signed_jar(path, name, content, key, certificate):
    """JAR mit genau einer, per SHA-256 signierten Datei, so wie F-Droid es verlangt."""
    section = f"Name: {name}\r\nSHA-256-Digest: {_b64_sha256(content)}\r\n\r\n".encode()
    manifest = b"Manifest-Version: 1.0\r\n\r\n" + section
    signature = (
        f"Signature-Version: 1.0\r\nSHA-256-Digest-Manifest: {_b64_sha256(manifest)}\r\n\r\n"
        f"Name: {name}\r\nSHA-256-Digest: {_b64_sha256(section)}\r\n\r\n"
    ).encode()
    pkcs7 = _openssl(
        "smime", "-sign", "-binary", "-noattr", "-md", "sha256", "-outform", "DER",
        "-signer", str(certificate), "-inkey", str(key), data=signature,
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as jar:
        jar.writestr("META-INF/MANIFEST.MF", manifest)
        jar.writestr("META-INF/REPO.SF", signature)
        jar.writestr("META-INF/REPO.RSA", pkcs7)
        jar.writestr(name, content)


class Repo:
    """Dateien liegen in /data/repo, der Signaturschlüssel in /data/repo_key.pem.

    Geht der Schlüssel verloren, müssen alle Clients die Quelle neu hinzufügen.
    """

    key_bits = 4096

    def __init__(self, settings, data_dir):
        self.settings = settings
        self.dir = data_dir / "repo"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.key = data_dir / "repo_key.pem"
        self.certificate = data_dir / "repo_cert.pem"
        self.meta_path = data_dir / "repo.json"
        # files: {sha256: {file, size, added, source, origin, asset, icon, package, name, manifest}}
        # skipped: GitHub-Dateien, die nicht passen und nicht erneut geladen werden sollen
        self.meta = {"timestamp": 0, "files": {}, "skipped": {}, **read_json(self.meta_path, {})}
        self.lock = threading.RLock()

    def prepare(self):
        """Beim Start: Schlüssel und Index anlegen, falls es sie noch nicht gibt."""
        with self.lock:
            if not self.key.exists() or not self.certificate.exists():
                log.info("Erzeuge Signaturschlüssel der Paketquelle")
                key, certificate = (p.with_suffix(".tmp") for p in (self.key, self.certificate))
                _openssl("req", "-x509", "-newkey", f"rsa:{self.key_bits}", "-sha256", "-nodes", "-days", "10950",
                         "-subj", "/CN=App-Manager", "-keyout", str(key), "-out", str(certificate))
                certificate.replace(self.certificate)
                key.replace(self.key)
            if not (self.dir / "entry.jar").exists():
                self.rebuild()

    def fingerprint(self):
        return _sha256(_openssl("x509", "-in", str(self.certificate), "-outform", "DER"))

    def files(self):
        with self.lock:
            return json.loads(json.dumps(self.meta["files"]))

    def sources(self):
        """Der eigene Bestand im Format eines geladenen Repos, damit auch Updates per ADB ihn nutzen."""
        with self.lock:
            return parse_index(self.dir.resolve().as_uri(), {"packages": self._packages()})

    def path(self, name):
        """Ausgelieferte Datei oder None. Nur Bekanntes, nie beliebige Pfade."""
        with self.lock:
            known = {"entry.jar", "entry.json", "index-v2.json"}
            for entry in self.meta["files"].values():
                known |= {entry["file"], entry["icon"]}
            return self.dir / name if name in known else None

    def add(self, source_path, source, origin=None, asset=None, expected=None):
        """Nimmt eine APK auf (verschiebt sie) und liefert ihren Eintrag."""
        info = read_apk(source_path)
        if expected and info["package"] != expected:
            raise ValueError(f"enthält {info['package']}, nicht {expected}")
        with open(source_path, "rb") as file:
            sha256 = hashlib.file_digest(file, "sha256").hexdigest()
        icon = self._icon(source_path, info.pop("icon"))
        with self.lock:
            if sha256 in self.meta["files"]:
                raise ValueError(f"{info['name']} {info['manifest']['versionName']} ist schon in der Paketquelle")
            name = f"{info['package']}_{info['manifest']['versionCode']}_{sha256[:8]}.apk"
            size = Path(source_path).stat().st_size
            shutil.move(source_path, self.dir / name)
            entry = {**info, "file": name, "size": size, "icon": icon, "source": source, "origin": origin,
                     "asset": asset, "added": int(time.time() * 1000)}
            self.meta["files"][sha256] = entry
            self.rebuild()
            return entry

    def remove(self, *hashes):
        with self.lock:
            removed = [self.meta["files"].pop(h) for h in hashes if h in self.meta["files"]]
            if not removed:
                return []
            self.rebuild()  # erst aus dem Index, dann von der Platte
            used = {e["icon"] for e in self.meta["files"].values()}
            for entry in removed:
                (self.dir / entry["file"]).unlink(missing_ok=True)
                if entry["icon"] and entry["icon"] not in used:
                    (self.dir / entry["icon"]).unlink(missing_ok=True)
            return removed

    def rebuild(self):
        with self.lock:
            config = self.settings.get()["repo"]
            # Clients übernehmen einen Index nur, wenn sein Zeitstempel neuer ist.
            timestamp = max(int(time.time() * 1000), self.meta["timestamp"] + 1)
            self.meta["timestamp"] = timestamp
            packages = self._packages()
            index = json.dumps({
                "repo": {
                    "name": {"en-US": config["name"]},
                    "description": {"en-US": f"{config['name']}, bereitgestellt vom App-Manager"},
                    "address": f"{config['url']}/fdroid/repo",
                    "timestamp": timestamp,
                },
                "packages": packages,
            }, ensure_ascii=False).encode()
            entry = json.dumps({
                "timestamp": timestamp, "version": 20002, "diffs": {},
                "index": {"name": "/index-v2.json", "sha256": _sha256(index), "size": len(index),
                          "numPackages": len(packages)},
            }).encode()
            jar = self.dir / "entry.jar.tmp"
            signed_jar(jar, "entry.json", entry, self.key, self.certificate)
            for name, content in (("index-v2.json", index), ("entry.json", entry)):
                tmp = self.dir / f"{name}.tmp"
                tmp.write_bytes(content)
                tmp.replace(self.dir / name)
            jar.replace(self.dir / "entry.jar")
            write_json(self.meta_path, self.meta)

    def _packages(self):
        packages = {}
        newest_first = sorted(
            self.meta["files"].items(), key=lambda f: (f[1]["manifest"]["versionCode"], f[1]["added"]), reverse=True
        )
        for sha256, entry in newest_first:
            added = entry["added"]
            package = packages.get(entry["package"])
            if not package:  # Name und Icon kommen von der neuesten Version
                metadata = {
                    "name": {"en-US": entry["name"]}, "added": added, "lastUpdated": added, "categories": [],
                    "preferredSigner": entry["manifest"]["signer"]["sha256"][0],
                }
                if entry["origin"]:
                    metadata["sourceCode"] = f"https://github.com/{entry['origin']}"
                    metadata["summary"] = {"en-US": entry["origin"]}
                if entry["icon"]:
                    icon = (self.dir / entry["icon"]).read_bytes()
                    metadata["icon"] = {"en-US": {"name": f"/{entry['icon']}", "sha256": _sha256(icon), "size": len(icon)}}
                package = packages[entry["package"]] = {"metadata": metadata, "versions": {}}
            package["metadata"]["added"] = min(package["metadata"]["added"], added)
            package["metadata"]["lastUpdated"] = max(package["metadata"]["lastUpdated"], added)
            package["versions"][sha256] = {
                "added": added,
                "file": {"name": f"/{entry['file']}", "sha256": sha256, "size": entry["size"]},
                "manifest": entry["manifest"],
            }
        return packages

    def _icon(self, apk_path, member):
        if not member:
            return None
        with zipfile.ZipFile(apk_path) as apk:
            data = apk.read(member)
        name = f"icon_{_sha256(data)[:16]}{Path(member).suffix}"
        (self.dir / name).write_bytes(data)
        return name

    # --- GitHub-Apps übernehmen

    def sync_github(self, apps, sources, progress, event):
        """Hält je GitHub-App die APKs des neuesten Releases vor, ältere fliegen raus."""
        keep = set()
        failed = set()
        for app in apps:
            try:
                assets = [
                    a for a in sources.release(app).get("assets", [])
                    if a["name"].lower().endswith(".apk") and re.search(app["asset"], a["name"], re.I)
                ]
                if not assets:
                    raise ValueError("keine APK im Release")
                # Nach der App fragen, nicht nur nach der Datei: derselbe Release kann für zwei Apps dienen.
                wanted = {f"{app['package']}:{a['id']}:{a.get('updated_at')}": a for a in assets}
                present = {e["asset"] for e in self.files().values() if e["asset"]}
                for asset_id, asset in wanted.items():
                    if asset_id not in present and asset_id not in self.meta["skipped"]:
                        progress(f"Paketquelle: {asset['name']} wird geladen")
                        self._fetch(app, asset, asset_id, event)
                keep |= set(wanted)
            except Exception as error:
                failed.add(app["package"])  # bei einem Ausfall den alten Stand behalten
                event("error", f"Paketquelle, {app['package']}: {error}")
        with self.lock:
            old = [
                h for h, e in self.meta["files"].items()
                if e["source"] == "github" and e["asset"] not in keep and e["package"] not in failed
            ]
            self.meta["skipped"] = {k: v for k, v in self.meta["skipped"].items() if k in keep}
            write_json(self.meta_path, self.meta)
            self.remove(*old)

    def _fetch(self, app, asset, asset_id, event):
        digest = asset.get("digest") or ""
        with tempfile.TemporaryDirectory(dir=self.dir) as tmp:
            path = Path(tmp) / "app.apk"
            download(asset["browser_download_url"], path,
                     digest.removeprefix("sha256:") if digest.startswith("sha256:") else None)
            try:
                entry = self.add(path, "github", app["repo"], asset_id, expected=app["package"])
            except ValueError as error:
                with self.lock:
                    self.meta["skipped"][asset_id] = str(error)
                log.info("Paketquelle: %s übergangen: %s", asset["name"], error)
                return
        event("ok", f"Paketquelle: {entry['name']} {entry['manifest']['versionName']} aufgenommen")
