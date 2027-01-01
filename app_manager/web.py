"""Weboberfläche: statische Dateien und JSON-API hinter einem Passwort."""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import core, tickets
from .settings import HOST

log = logging.getLogger("app-manager")

STATIC = Path(__file__).parent / "static"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
SESSION_DAYS = 30
MAX_BODY = 1 << 20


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
        }

    def state(self, _):
        return {**self.worker.snapshot(), "settings": self.settings.public()}

    def save_settings(self, data):
        before = self.settings.get()
        self.settings.update(data)
        self.worker.settings_changed()
        after = self.settings.get()
        if any(before[k] != after[k] for k in ("repos", "github", "exclude", "include")):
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
        if path == "/healthz":
            self._send(200, {"ok": True})
        elif path in FILES:
            name, content_type = FILES[path]
            self._send(200, (STATIC / name).read_bytes(), content_type)
        elif path == "/api/state":
            self._dispatch(path, {})
        else:
            self._send(404, {"error": "Nicht gefunden"})

    def do_POST(self):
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

    def _dispatch(self, path, data):
        if not self._authorized():
            return self._send(401, {"error": "Nicht angemeldet"})
        route = self.server.api.routes.get(path)
        if not route:
            return self._send(404, {"error": "Nicht gefunden"})
        try:
            self._send(200, route(data))
        except ApiError as error:
            self._send(error.status, {"error": str(error)})
        except (ValueError, TypeError, AttributeError) as error:
            self._send(400, {"error": str(error)})
        except (core.DeviceError, tickets.TicketError) as error:
            self._send(502, {"error": str(error)})


def make_server(address, settings, worker, data_dir):
    server = ThreadingHTTPServer(address, Handler)
    server.auth = Auth(data_dir)
    server.api = Api(settings, worker)
    return server
