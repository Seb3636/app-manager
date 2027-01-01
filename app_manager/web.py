"""Weboberfläche: statische Dateien und JSON-API hinter einem Passwort."""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import core, tickets
from .backup import BackupError
from .settings import HOST, sftp_config

log = logging.getLogger("app-manager")

STATIC = Path(__file__).parent / "static"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
SESSION_DAYS = 30
MAX_BODY = 1 << 20
MAX_APK = 1 << 30
APK_TYPE = "application/vnd.android.package-archive"
REPO_PATH = "/fdroid/repo/"
REPO_USER = "fdroid"
REPO_TYPES = {".apk": APK_TYPE, ".jar": "application/java-archive", ".json": "application/json",
              ".png": "image/png", ".webp": "image/webp"}


class Auth:
    def __init__(self, data_dir):
        self.password = os.environ.get("APP_PASSWORD") or self._stored(data_dir / "password", "Initiales Passwort")
        secret = self._stored(data_dir / "session_key")
        # Ein neues Passwort macht alle Sitzungen ungültig.
        self.key = hashlib.sha256(f"{secret}|{self.password}".encode()).digest()
        self.lock = threading.Lock()

    @staticmethod
    def _stored(path, label=None):
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as file:
                file.write(secrets.token_urlsafe(12 if label else 32))
            if label:
                log.info("%s: %s", label, path.read_text())
        return path.read_text().strip()

    def login(self, password):
        with self.lock:  # Fehlversuche nacheinander, höchstens einer pro Sekunde
            if hmac.compare_digest(password.encode(), self.password.encode()):
                expires = str(int(time.time()) + SESSION_DAYS * 86400)
                return f"{expires}.{self._sign(expires)}"
            time.sleep(1)
        return None

    def valid(self, token):
        expires, _, signature = token.partition(".")
        return (
            hmac.compare_digest(signature.encode(), self._sign(expires).encode())
            and int(expires) > time.time()
        )

    def _sign(self, text):
        return hmac.new(self.key, text.encode(), "sha256").hexdigest()


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Api:
    def __init__(self, settings, worker):
        self.settings = settings
        self.worker = worker
        self.routes = {
            "/api/state": self.state, "/api/settings": self.save_settings, "/api/run": self.run,
            "/api/pair": self.pair, "/api/tickets": self.ticket, "/api/tickets/test": self.test_tickets,
            "/api/repo/delete": self.delete_apk,
            "/api/backup/run": self.run_backup, "/api/backup/list": lambda _: self.worker.backup.listing(),
            "/api/backup/test": self.test_sftp, "/api/backup/forget-host": self.forget_host,
            "/api/backup/restore": self.restore,
        }

    def state(self, _):
        return {**self.worker.snapshot(), "settings": self.settings.public(), "repo": self.repo_state(),
                "ssh_key": self.worker.backup.public_key(),
                "sftp_host_key": self.worker.backup.host_fingerprint(self.settings.get()["backup"]["sftp"])}

    def run_backup(self, _):
        self.worker.request_backup()
        return {"ok": True}

    def _sftp(self, data):
        return sftp_config(data, self.settings.get()["backup"]["sftp"])

    def test_sftp(self, data):
        config = self._sftp(data)
        self.worker.backup.check_sftp(config)
        return {"host_key": self.worker.backup.host_fingerprint(config)}

    def forget_host(self, data):
        self.worker.backup.forget_host(self._sftp(data))
        return {"ok": True}

    def restore(self, data):
        if self.worker.snapshot()["busy"]:
            raise ApiError(409, "Gerade läuft noch eine Aktion, bitte danach erneut versuchen")
        self.worker.backup.stage(str(data.get("target")), str(data.get("name")), str(data.get("password") or ""))
        log.info("Neustart zum Wiederherstellen von %s", data.get("name"))
        # Erst antworten, dann beenden; Docker startet den Container neu und der Start spielt alles ein.
        threading.Timer(1, os.kill, (os.getpid(), signal.SIGTERM)).start()
        return {"ok": True}

    def repo_link(self, scheme_prefix=False):
        """Adresse samt Fingerabdruck; mit fdroidrepos:// öffnet sie direkt die F-Droid-App."""
        config = self.settings.get()["repo"]
        if not config["url"]:
            return ""
        scheme, rest = config["url"].split("://", 1)
        if scheme_prefix:
            scheme = {"https": "fdroidrepos", "http": "fdroidrepo"}[scheme]
        login = f"{REPO_USER}:{config['password']}@" if config["password"] else ""
        return f"{scheme}://{login}{rest}{REPO_PATH.rstrip('/')}?fingerprint={self.worker.repo.fingerprint().upper()}"

    def repo_state(self):
        apps = {}
        for sha256, e in self.worker.repo.files().items():
            app = apps.setdefault(e["package"], {"package": e["package"], "versions": []})
            app["versions"].append({
                "sha256": sha256, "name": e["name"], "icon": e["icon"], "code": e["manifest"]["versionCode"],
                "version": e["manifest"]["versionName"], "abis": e["manifest"].get("nativecode", []),
                "size": e["size"], "added": e["added"] / 1000, "origin": e["origin"], "source": e["source"],
            })
        for app in apps.values():
            app["versions"].sort(key=lambda v: (v["code"], v["added"]), reverse=True)
            app |= {k: app["versions"][0][k] for k in ("name", "icon")}
        return {"link": self.repo_link(), "app_link": self.repo_link(True),
                "apps": sorted(apps.values(), key=lambda a: a["name"].lower())}

    def delete_apk(self, data):
        for entry in self.worker.repo.remove(str(data.get("sha256") or "")):
            self.worker.event("info", f"Paketquelle: {entry['name']} {entry['manifest']['versionName']} gelöscht")
            self.worker.request()
        return self.state(None)

    def upload(self, stream, length):
        with tempfile.TemporaryDirectory(dir=self.worker.repo.dir) as tmp:
            path = Path(tmp) / "upload.apk"
            with open(path, "wb") as out:
                while length and (chunk := stream.read(min(length, 1 << 20))):
                    out.write(chunk)
                    length -= len(chunk)
            if length:
                raise ApiError(400, "Die Datei kam unvollständig an")
            entry = self.worker.repo.add(path, "upload")
        self.worker.event("ok", f"Paketquelle: {entry['name']} {entry['manifest']['versionName']} hochgeladen")
        self.worker.request()
        return self.state(None)

    def qr_code(self):
        link = self.repo_link(True)
        if not link:
            raise ApiError(404, "Keine Adresse eingetragen")
        return subprocess.run(["qrencode", "-t", "SVG", "-o", "-"], input=link.encode(),
                              capture_output=True, check=True).stdout

    def save_settings(self, data):
        before = self.settings.get()
        self.settings.update(data)
        self.worker.settings_changed()
        after = self.settings.get()
        if before["repo"] != after["repo"]:
            self.worker.repo.rebuild()
        if any(before[k] != after[k] for k in ("repos", "github", "exclude", "include", "repo")):
            self.worker.request()
        else:
            addresses = {d["id"]: d["address"] for d in before["devices"]}
            changed = [d["id"] for d in after["devices"] if addresses.get(d["id"]) != d["address"]]
            if changed:
                self.worker.request(changed)
        return self.state(None)

    def run(self, data):
        device, packages = data.get("device"), data.get("packages")
        if packages is not None and not (isinstance(packages, list) and packages):
            raise ApiError(400, "Keine App ausgewählt")
        self.worker.request([device] if device else None, bool(data.get("install")), packages)
        return {"ok": True}

    def pair(self, data):
        host, code = str(data.get("host") or "").strip(), str(data.get("code") or "").strip()
        ports = [str(data.get(k) or "").strip() for k in ("pair_port", "connect_port")]
        if not re.fullmatch(HOST, host):
            raise ApiError(400, "Ungültige IP-Adresse")
        if not all(re.fullmatch(r"\d{1,5}", p) for p in ports) or not re.fullmatch(r"\d{6}", code):
            raise ApiError(400, "Ports bestehen aus Ziffern, der Kopplungscode aus sechs Ziffern")
        if not str(data.get("name") or "").strip():
            raise ApiError(400, "Der Gerätename fehlt")
        core.pair(host, ports[0], code, ports[1])
        address = f"{host}:5555"
        if not any(d["address"] == address for d in self.settings.get()["devices"]):
            self.settings.add_device(data["name"], address)
        return self.state(None)

    def ticket(self, data):
        short = str(data.get("short") or "").strip()
        if not short:
            raise ApiError(400, "Der Betreff fehlt")
        config = self.settings.get()["tickets"]
        if not (config["url"] and config["key"]):
            raise ApiError(400, "Die Ticket-Anbindung ist noch nicht eingerichtet")
        priority = data.get("priority") if data.get("priority") in ("low", "normal", "high") else "normal"
        return {"ticket": self.worker.create_ticket(short, str(data.get("details") or ""), priority)}

    def test_tickets(self, data):
        url = str(data.get("url") or "").strip().rstrip("/")
        key = str(data.get("key") or "").strip() or self.settings.get()["tickets"]["key"]
        if not re.match(r"https?://", url) or not key:
            raise ApiError(400, "Cockpit-Adresse (mit http:// oder https://) und API-Key eintragen")
        tickets.check(url, key)
        return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    server_version = "app-manager"
    sys_version = ""
    timeout = 60

    def log_message(self, *args):
        pass

    def _send(self, status, body, content_type="application/json", cookie=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if content_type == "application/json" else "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        if cookie is not None:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            age = SESSION_DAYS * 86400 if cookie else 0
            self.send_header("Set-Cookie", f"am_session={cookie}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{secure}")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        try:
            morsel = SimpleCookie(self.headers.get("Cookie", "")).get("am_session")
            return bool(morsel) and self.server.auth.valid(morsel.value)
        except (CookieError, ValueError):
            return False

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith(REPO_PATH):
            self._repo_file(path.removeprefix(REPO_PATH))
        elif path == "/api/repo/qr.svg":
            self._dispatch(path, {}, lambda _: self.server.api.qr_code(), "image/svg+xml")
        elif path == "/healthz":
            self._send(200, {"ok": True})
        elif path in FILES:
            name, content_type = FILES[path]
            self._send(200, (STATIC / name).read_bytes(), content_type)
        elif path == "/api/state":
            self._dispatch(path, {})
        else:
            self._send(404, {"error": "Nicht gefunden"})

    def do_HEAD(self):
        path = self.path.split("?")[0]
        if path.startswith(REPO_PATH):
            self._repo_file(path.removeprefix(REPO_PATH))
        else:
            self._send(404, {"error": "Nicht gefunden"})

    def _repo_authorized(self, password):
        scheme, _, value = self.headers.get("Authorization", "").partition(" ")
        expected = base64.b64encode(f"{REPO_USER}:{password}".encode())
        return scheme.lower() == "basic" and hmac.compare_digest(value.strip().encode(), expected)

    def _repo_file(self, name):
        """Liefert die Paketquelle aus. F-Droid kennt nur Basic Auth, keine Anmeldung per Cookie."""
        config = self.server.api.settings.get()["repo"]
        path = self.server.api.worker.repo.path(name) if config["enabled"] else None
        # Die Verwaltung zeigt Icons von hier, deshalb gilt auch ihre Anmeldung.
        if config["password"] and not self._repo_authorized(config["password"]) and not self._authorized():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="F-Droid"')
            self.send_header("Content-Length", "0")
            return self.end_headers()
        try:
            file = open(path, "rb") if path else None
        except FileNotFoundError:  # gerade gelöscht
            file = None
        if not file:
            return self._send(404, {"error": "Nicht gefunden"})
        with file:
            size = os.fstat(file.fileno()).st_size
            # F-Droid setzt abgebrochene Downloads mit "bytes=N-" fort.
            resume = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range", ""))
            start = int(resume[1]) if resume else 0
            if start and start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            self.send_response(206 if resume else 200)
            if resume:
                self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(size - start))
            self.send_header("Content-Type", REPO_TYPES[path.suffix])
            self.send_header("X-Content-Type-Options", "nosniff")
            # Der Index muss immer frisch sein, APKs und Icons tragen ihre Prüfsumme im Namen.
            self.send_header("Cache-Control", "no-cache" if path.suffix in (".jar", ".json") else "private, max-age=86400")
            self.end_headers()
            if self.command != "HEAD":
                file.seek(start)
                shutil.copyfileobj(file, self.wfile, 1 << 18)

    def do_POST(self):
        if self.path == "/api/repo/upload":
            return self._upload()
        # Fremde Seiten können JSON nicht ohne CORS-Freigabe schicken (Schutz vor CSRF).
        if self.headers.get_content_type() != "application/json":
            return self._send(415, {"error": "JSON erwartet"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= MAX_BODY:
                return self._send(413, {"error": "Anfrage zu groß"})
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"error": "Ungültiges JSON"})
        if self.path == "/api/login":
            token = self.server.auth.login(str(data.get("password") or ""))
            if not token:
                return self._send(401, {"error": "Passwort falsch"})
            return self._send(200, {"ok": True}, cookie=token)
        if self.path == "/api/logout":
            return self._send(200, {"ok": True}, cookie="")
        self._dispatch(self.path, data)

    def _upload(self):
        # Auch dieser Typ geht nicht ohne CORS-Freigabe über fremde Seiten.
        if self.headers.get_content_type() != APK_TYPE:
            return self._send(415, {"error": "APK erwartet"})
        length = self.headers.get("Content-Length") or ""
        if not length.isdigit() or not 0 < int(length) <= MAX_APK:
            return self._send(413, {"error": "Die Datei ist leer oder größer als 1 GB"})
        self._dispatch(self.path, {}, lambda _: self.server.api.upload(self.rfile, int(length)))

    def _dispatch(self, path, data, route=None, content_type="application/json"):
        if not self._authorized():
            return self._send(401, {"error": "Nicht angemeldet"})
        route = route or self.server.api.routes.get(path)
        if not route:
            return self._send(404, {"error": "Nicht gefunden"})
        try:
            self._send(200, route(data), content_type)
        except ApiError as error:
            self._send(error.status, {"error": str(error)})
        except (ValueError, TypeError, AttributeError) as error:
            self._send(400, {"error": str(error)})
        except (core.DeviceError, tickets.TicketError, BackupError) as error:
            self._send(502, {"error": str(error)})


def make_server(address, settings, worker, data_dir):
    server = ThreadingHTTPServer(address, Handler)
    server.auth = Auth(data_dir)
    server.api = Api(settings, worker)
    return server
