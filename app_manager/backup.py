"""Sicherung von /data in einen lokalen Ordner und per SFTP, Wiederherstellung beim Neustart."""

import base64
import hashlib
import io
import json
import logging
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import paramiko
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from paramiko.hostkeys import HostKeyEntry

from .core import read_json, write_json

log = logging.getLogger("app-manager")

# Alles außer dem Cache. state.json und failures.json sparen nach der Wiederherstellung doppelte Tickets.
CONTENT = (
    "settings.json", "password", "session_key", "state.json", "failures.json", "ssh_key", "known_hosts.json",
    "repo.json", "repo_key.pem", "repo_cert.pem", "repo", ".android",
)
NAME = re.compile(r"app-manager_\d{8}-\d{6}\.tar\.gz(\.enc)?")
PENDING = "restore-pending"
PREVIOUS = "before-restore"
# Lässt sich im Notfall ohne den App-Manager mit demselben openssl-Aufruf entschlüsseln (siehe README).
CIPHER = ("-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256", "-pass", "env:BACKUP_PASSWORD")


class BackupError(Exception):
    pass


def _crypt(source, target, password, decrypt=False):
    result = subprocess.run(
        ["openssl", "enc", "-d" if decrypt else "-e", *CIPHER, "-in", str(source), "-out", str(target)],
        env={**os.environ, "BACKUP_PASSWORD": password}, capture_output=True, text=True,
    )
    if result.returncode:
        raise BackupError("Das Backup-Passwort stimmt nicht" if decrypt else f"Verschlüsseln fehlgeschlagen: {result.stderr.strip()}")


def _fingerprint(key):
    """Wie ssh-keygen -l ihn anzeigt."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip("=")


# --- Ziele -------------------------------------------------------------------
# Jedes Ziel kann put, get, names und delete. put schreibt erst .part und benennt dann um.


class LocalTarget:
    label = "Lokaler Ordner"

    def __init__(self, directory):
        self.dir = Path(directory)
        if not self.dir.is_dir():
            raise BackupError(f"Der Ordner {directory} ist nicht in den Container eingebunden")

    def put(self, source, name):
        part = self.dir / f"{name}.part"
        try:
            shutil.copyfile(source, part)
            part.replace(self.dir / name)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    def get(self, name, target):
        shutil.copyfile(self.dir / name, target)

    def names(self):
        return {p.name: p.stat().st_size for p in self.dir.iterdir() if p.is_file()}

    def delete(self, name):
        (self.dir / name).unlink()


class SftpTarget:
    label = "SFTP"

    def __init__(self, sftp, path):
        self.sftp = sftp
        self.dir = path

    def _path(self, name):
        return posixpath.join(self.dir, name)

    def prepare(self):
        """Zielordner samt übergeordneter Ordner anlegen."""
        current = "/" if self.dir.startswith("/") else ""
        for part in filter(None, self.dir.split("/")):
            current = posixpath.join(current, part)
            try:
                self.sftp.stat(current)
            except FileNotFoundError:
                self.sftp.mkdir(current)

    def put(self, source, name):
        part = self._path(f"{name}.part")
        try:
            self.sftp.open(part, "w").close()
            try:
                self.sftp.chmod(part, 0o600)  # vor dem Inhalt, der ist nur für dieses Konto bestimmt
            except OSError:
                pass  # manche Server kennen keine Rechte
            self.sftp.put(str(source), part)  # prüft die Größe nach dem Hochladen
            self.sftp.rename(part, self._path(name))
        except BaseException:
            try:
                self.sftp.remove(part)
            except Exception:
                pass
            raise

    def get(self, name, target):
        self.sftp.get(self._path(name), str(target))

    def names(self):
        return {a.filename: a.st_size for a in self.sftp.listdir_attr(self.dir or ".") if stat.S_ISREG(a.st_mode)}

    def delete(self, name):
        self.sftp.remove(self._path(name))


class Backup:
    def __init__(self, settings, repo, data_dir):
        self.settings = settings
        self.repo = repo
        self.data_dir = data_dir
        self.local_dir = os.environ.get("BACKUP_PATH", "/backup")
        self.key_path = data_dir / "ssh_key"
        self.known_hosts = data_dir / "known_hosts.json"  # {"host:port": [Typ, Schlüssel]}

    # --- SFTP

    def prepare(self):
        """Beim Start: eigenen SSH-Schlüssel für die Anmeldung am SFTP-Server anlegen."""
        if not self.key_path.exists():
            pem = Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
            tmp = self.key_path.with_suffix(".tmp")
            tmp.write_bytes(pem)
            tmp.replace(self.key_path)

    def public_key(self):
        key = paramiko.Ed25519Key.from_private_key_file(str(self.key_path))
        return f"{key.get_name()} {key.get_base64()} app-manager"

    def host_fingerprint(self, config):
        pinned = read_json(self.known_hosts, {}).get(f"{config['host']}:{config['port']}")
        return _fingerprint(base64.b64decode(pinned[1])) if pinned else None

    def forget_host(self, config):
        hosts = read_json(self.known_hosts, {})
        hosts.pop(f"{config['host']}:{config['port']}", None)
        write_json(self.known_hosts, hosts)

    @contextmanager
    def sftp(self, config):
        host, port = config["host"], config["port"]
        address = f"{host}:{port}"
        name = host if port == 22 else f"[{host}]:{port}"
        client = paramiko.SSHClient()
        pinned = read_json(self.known_hosts, {}).get(address)
        if pinned:
            entry = HostKeyEntry.from_line(f"{name} {pinned[0]} {pinned[1]}")
            client.get_host_keys().add(name, pinned[0], entry.key)
        else:  # beim ersten Mal vertrauen und merken, danach muss der Schlüssel gleich bleiben
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            try:
                client.connect(
                    host, port, config["user"], password=config["password"] or None,
                    pkey=paramiko.Ed25519Key.from_private_key_file(str(self.key_path)),
                    look_for_keys=False, allow_agent=False, timeout=20, banner_timeout=20, auth_timeout=20,
                )
                if not pinned:
                    key = client.get_transport().get_remote_server_key()
                    write_json(self.known_hosts, {**read_json(self.known_hosts, {}), address: [key.get_name(), key.get_base64()]})
                sftp = client.open_sftp()
                sftp.get_channel().settimeout(120)
            except paramiko.BadHostKeyException as error:
                raise BackupError(
                    f"Der SFTP-Server hat einen anderen Host-Key als bisher ({_fingerprint(error.key.asbytes())}). "
                    "Nur wenn das gewollt ist, den gespeicherten Host-Key zurücksetzen.") from None
            except paramiko.AuthenticationException:
                raise BackupError("Der SFTP-Server lehnt die Anmeldung ab") from None
            except (OSError, EOFError, paramiko.SSHException) as error:
                raise BackupError(f"SFTP-Server nicht erreichbar: {error}") from error
            yield SftpTarget(sftp, config["path"])
        finally:
            client.close()

    def check_sftp(self, config):
        """Anmelden, Ordner anlegen und einmal schreiben."""
        with self.sftp(config) as target:
            with _errors("SFTP"), tempfile.NamedTemporaryFile() as probe:
                probe.write(b"test")
                probe.flush()
                target.prepare()
                target.put(probe.name, "app-manager_test")
                target.delete("app-manager_test")

    @contextmanager
    def target(self, kind, config):
        if kind == "sftp":
            with self.sftp(config["sftp"]) as target:
                yield target
        else:
            yield LocalTarget(self.local_dir)

    # --- Sichern

    def run(self, progress):
        """Sichert auf alle aktiven Ziele; liefert (Dateiname, Größe, {Ziel: Fehler})."""
        config = self.settings.get()["backup"]
        kinds = [k for k in ("local", "sftp") if config[k]["enabled"]]
        if not kinds:
            raise BackupError("Kein Backup-Ziel eingeschaltet")
        name = time.strftime("app-manager_%Y%m%d-%H%M%S.tar.gz") + (".enc" if config["encrypt"] else "")
        errors = {}
        with tempfile.TemporaryDirectory(dir=self.data_dir, prefix="backup-") as tmp:
            progress("Backup wird erstellt")
            archive = Path(tmp) / "archive.tar.gz"
            self._pack(Path(tmp) / "snapshot", archive)
            if config["encrypt"]:
                encrypted = Path(tmp) / "archive.enc"
                _crypt(archive, encrypted, config["password"])
                archive = encrypted
            size = archive.stat().st_size
            for kind in kinds:
                label = LocalTarget.label if kind == "local" else SftpTarget.label
                progress(f"Backup wird gespeichert: {label}")
                try:
                    with self.target(kind, config) as target, _errors(label):
                        if kind == "sftp":
                            target.prepare()
                        target.put(archive, name)
                        for old in sorted(filter(NAME.fullmatch, target.names()), reverse=True)[config["keep"]:]:
                            target.delete(old)
                except BackupError as error:
                    errors[label] = str(error)
        return name, size, errors

    def _pack(self, snapshot, archive):
        # Alle Dateien werden durch Umbenennen ersetzt, nie überschrieben. Hardlinks ergeben deshalb
        # sofort einen stimmigen Stand, während die Weboberfläche weiterläuft.
        snapshot.mkdir()
        with self.repo.lock:
            for item in CONTENT:
                source = self.data_dir / item
                for path in [source] if source.is_file() else sorted(source.glob("*")):
                    if path.is_file() and path.suffix != ".tmp":
                        link = snapshot / path.relative_to(self.data_dir)
                        link.parent.mkdir(exist_ok=True)
                        os.link(path, link)
        manifest = json.dumps({"app": "app-manager", "format": 1, "created": int(time.time())}).encode()
        with tarfile.open(archive, "w:gz", compresslevel=1) as tar:  # APKs sind schon komprimiert
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(manifest), 0o600
            tar.addfile(info, io.BytesIO(manifest))
            for path in sorted(snapshot.rglob("*")):
                tar.add(path, str(path.relative_to(snapshot)), recursive=False)

    def listing(self):
        """Vorhandene Backups je eingeschaltetem Ziel."""
        config = self.settings.get()["backup"]
        result = {}
        for kind in ("local", "sftp"):
            if not config[kind]["enabled"]:
                continue
            try:
                with self.target(kind, config) as target, _errors(kind):
                    names = target.names()
                files = [{"name": n, "size": names[n]} for n in sorted(filter(NAME.fullmatch, names), reverse=True)]
                result[kind] = {"files": files, "error": None}
            except BackupError as error:
                result[kind] = {"files": [], "error": str(error)}
        return result

    # --- Wiederherstellen

    def stage(self, kind, name, password):
        """Holt und prüft ein Backup und legt es bereit; eingespielt wird es beim nächsten Start."""
        if kind not in ("local", "sftp") or not NAME.fullmatch(name):
            raise BackupError("Unbekanntes Backup")
        config = self.settings.get()["backup"]
        with tempfile.TemporaryDirectory(dir=self.data_dir, prefix="backup-") as tmp:
            archive, content = Path(tmp) / "archive", Path(tmp) / "content"
            with self.target(kind, config) as target, _errors("Holen des Backups"):
                target.get(name, archive)
            if name.endswith(".enc"):
                plain = Path(tmp) / "plain"
                _crypt(archive, plain, password or config["password"], decrypt=True)
                archive = plain
            try:
                with tarfile.open(archive, "r:gz") as tar:
                    tar.extractall(content, filter="data")
                manifest = json.loads((content / "manifest.json").read_text())
                if manifest["app"] != "app-manager" or manifest["format"] != 1:
                    raise ValueError("falsches Format")
                json.loads((content / "settings.json").read_text())
            except (tarfile.TarError, OSError, EOFError, ValueError, KeyError, TypeError) as error:
                raise BackupError(f"Das Backup ist beschädigt: {error}") from error
            names = [n for n in CONTENT if (content / n).exists()]
            write_json(content / "manifest.json", {**manifest, "names": names})
            pending = self.data_dir / PENDING
            shutil.rmtree(pending, ignore_errors=True)
            content.rename(pending)


@contextmanager
def _errors(label):
    try:
        yield
    except (OSError, EOFError, paramiko.SSHException) as error:
        raise BackupError(f"{label}: {error}") from error


def apply_pending(data_dir):
    """Ganz am Anfang des Starts: bereitgelegtes Backup einspielen. Der alte Stand bleibt einmal erhalten."""
    for leftover in data_dir.glob("backup-*"):  # abgebrochene Sicherungen
        shutil.rmtree(leftover, ignore_errors=True)
    pending, previous = data_dir / PENDING, data_dir / PREVIOUS
    if not (pending / "manifest.json").exists():
        return False
    names = json.loads((pending / "manifest.json").read_text())["names"]
    # Bricht der Start mittendrin ab, macht der nächste weiter: Was in names steht, aber nicht mehr
    # bereitliegt, ist schon eingespielt.
    started = pending / "started"
    if not started.exists():
        shutil.rmtree(previous, ignore_errors=True)
        previous.mkdir()
        started.touch()
    for name in CONTENT:
        if name in names and not (pending / name).exists():
            continue
        if (data_dir / name).exists() and not (previous / name).exists():
            (data_dir / name).rename(previous / name)
        if name in names:
            (pending / name).rename(data_dir / name)
    shutil.rmtree(pending)
    log.info("Backup wiederhergestellt, der vorherige Stand liegt in %s", previous)
    return True
