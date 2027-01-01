"""Einstellungen: werden in der Weboberfläche gepflegt und liegen in /data/settings.json."""

import copy
import datetime as dt
import re
import secrets
import threading
from urllib.parse import urlsplit

from .core import read_json, write_json

DEFAULTS = {
    "devices": [],  # {id, name, address}
    "repos": ["https://f-droid.org/repo", "https://apt.izzysoft.de/fdroid/repo"],
    "github": [],  # {package, repo, asset, prerelease}
    "exclude": [],
    "include": [],
    "schedule": "04:00",
    "retry_minutes": 30,
    "auto_update": True,
    "repo": {"enabled": True, "url": "", "name": "App-Manager", "password": "", "github": True},
    "tickets": {"enabled": False, "url": "", "key": "", "offline_days": 3, "on_rejected": True,
                "on_backup": True},
    "backup": {
        "enabled": False, "schedule": "03:00", "keep": 14, "encrypt": False, "password": "",
        "local": {"enabled": True},
        "sftp": {"enabled": False, "host": "", "port": 22, "user": "", "password": "", "path": "app-manager"},
    },
}

HOST = r"[A-Za-z0-9][A-Za-z0-9.-]*"
PACKAGE = r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+"


def _match(pattern, value, message):
    value = str(value or "").strip()
    if not re.fullmatch(pattern, value):
        raise ValueError(f"{message}: {value or '(leer)'}")
    return value


def _url(value, message):
    value = str(value or "").strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"{message}: {value or '(leer)'}")
    return value


def _number(value, low, high, message):
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = low - 1
    if not low <= number <= high:
        raise ValueError(f"{message} muss zwischen {low} und {high} liegen")
    return number


def _device(raw):
    address = _match(rf"{HOST}(:\d{{1,5}})?", raw.get("address"), "Ungültige Adresse")
    name = str(raw.get("name") or "").strip()[:60]
    if not name:
        raise ValueError("Der Gerätename fehlt")
    return {
        "id": _match(r"[0-9a-f]{12}", raw.get("id") or secrets.token_hex(6), "Ungültige Geräte-ID"),
        "name": name,
        "address": address if ":" in address else f"{address}:5555",
    }


def _github(raw):
    asset = str(raw.get("asset") or "").strip()
    try:
        re.compile(asset)
    except re.error as error:
        raise ValueError(f"Ungültiger Dateifilter '{asset}': {error}") from error
    return {
        "package": _match(PACKAGE, raw.get("package"), "Ungültiger Paketname"),
        "repo": _match(r"[\w.-]+/[\w.-]+", raw.get("repo"), "GitHub-Repo bitte als besitzer/projekt angeben"),
        "asset": asset,
        "prerelease": bool(raw.get("prerelease")),
    }


def _tickets(raw, old):
    tickets = {
        "enabled": bool(raw.get("enabled")),
        "url": _url(raw["url"], "Ungültige Cockpit-Adresse") if raw.get("url") else "",
        # Die Oberfläche bekommt den Key nie zu sehen; leer heißt "unverändert".
        "key": str(raw.get("key") or "").strip() or old["key"],
        "offline_days": _number(raw.get("offline_days"), 0, 365, "Tage bis zum Ticket"),
        "on_rejected": bool(raw.get("on_rejected")),
        "on_backup": bool(raw.get("on_backup")),
    }
    if tickets["enabled"] and not (tickets["url"] and tickets["key"]):
        raise ValueError("Für Tickets werden Cockpit-Adresse und API-Key gebraucht")
    return tickets


def _repo(raw):
    url = str(raw.get("url") or "").strip()
    password = str(raw.get("password") or "").strip()
    # Steckt auch im Link für die App, deshalb nur Zeichen, die dort nichts bedeuten.
    if password and not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", password):
        raise ValueError("Passwort der Paketquelle: 12 bis 64 Zeichen, nur Buchstaben, Ziffern, - und _")
    return {
        "enabled": bool(raw.get("enabled")),
        "url": _url(url, "Ungültige Adresse der Paketquelle").removesuffix("/fdroid/repo") if url else "",
        "name": str(raw.get("name") or "").strip()[:60] or "App-Manager",
        "password": password,
        "github": bool(raw.get("github")),
    }


def _time(value):
    try:
        return dt.datetime.strptime(str(value), "%H:%M").strftime("%H:%M")
    except ValueError:
        raise ValueError("Uhrzeit bitte als HH:MM angeben") from None


def sftp_config(raw, old, required=True):
    config = {
        "enabled": bool(raw.get("enabled")),
        "host": str(raw.get("host") or "").strip(), "user": str(raw.get("user") or "").strip(),
        "port": _number(raw.get("port") or 22, 1, 65535, "Der SFTP-Port"),
        "path": str(raw.get("path") or "").strip().rstrip("/") or ("/" if str(raw.get("path")).startswith("/") else ""),
        "password": str(raw.get("password") or "") or old["password"],  # leer heißt "unverändert"
    }
    if required:
        _match(HOST, config["host"], "Ungültiger SFTP-Server")
        if not config["user"]:
            raise ValueError("Der SFTP-Benutzer fehlt")
    return config


def _backup(raw, old):
    sftp = raw.get("sftp") or {}
    backup = {
        "enabled": bool(raw.get("enabled")), "schedule": _time(raw.get("schedule")),
        "keep": _number(raw.get("keep"), 1, 1000, "Anzahl der Backups"),
        "encrypt": bool(raw.get("encrypt")),
        "password": str(raw.get("password") or "") or old["password"],
        "local": {"enabled": bool((raw.get("local") or {}).get("enabled"))},
        "sftp": sftp_config(sftp, old["sftp"], required=bool(sftp.get("enabled"))),
    }
    if backup["encrypt"] and len(backup["password"]) < 12:
        raise ValueError("Das Backup-Passwort braucht mindestens 12 Zeichen")
    if backup["enabled"] and not (backup["local"]["enabled"] or backup["sftp"]["enabled"]):
        raise ValueError("Für das Backup ist kein Ziel eingeschaltet")
    return backup


def validate(raw, old):
    """Nimmt auch Teiländerungen an; was fehlt, bleibt wie in old."""
    raw = {**old, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    devices = [_device(d) for d in raw["devices"]]
    for key, label in (("id", "Geräte-ID"), ("name", "Gerätename"), ("address", "Adresse")):
        values = [d[key] for d in devices]
        if len(set(values)) != len(values):
            raise ValueError(f"{label} ist doppelt vergeben")
    github = [_github(g) for g in raw["github"]]
    if len({g["package"] for g in github}) != len(github):
        raise ValueError("Ein Paket ist unter GitHub doppelt eingetragen")
    return {
        "devices": devices,
        "repos": list(dict.fromkeys(_url(r, "Ungültige Repo-Adresse") for r in raw["repos"])),
        "github": github,
        "exclude": sorted({_match(PACKAGE, p, "Ungültiger Paketname") for p in raw["exclude"]}),
        "include": sorted({_match(PACKAGE, p, "Ungültiger Paketname") for p in raw["include"]}),
        "schedule": _time(raw["schedule"]),
        "retry_minutes": _number(raw["retry_minutes"], 1, 1440, "Abstand der Wiederholungen"),
        "auto_update": bool(raw["auto_update"]),
        "repo": _repo(raw["repo"]),
        "backup": _backup(raw["backup"], old["backup"]),
        "tickets": _tickets(raw["tickets"], old["tickets"]),
    }


class Settings:
    def __init__(self, data_dir):
        self.path = data_dir / "settings.json"
        self.lock = threading.Lock()
        # Auch in den Unterpunkten auffüllen, was eine ältere Version noch nicht kannte.
        stored = read_json(self.path, {})
        self.values = {
            k: {**default, **stored.get(k, {})} if isinstance(default, dict) else stored.get(k, default)
            for k, default in copy.deepcopy(DEFAULTS).items()
        }

    def get(self):
        with self.lock:
            return copy.deepcopy(self.values)

    def public(self):
        values = self.get()
        values["tickets"]["has_key"] = bool(values["tickets"].pop("key"))
        backup = values["backup"]
        for part in (backup, backup["sftp"]):
            part["has_password"] = bool(part.pop("password"))
        return values

    def update(self, raw):
        with self.lock:
            self.values = validate(raw, self.values)
            write_json(self.path, self.values)

    def add_device(self, name, address):
        device = _device({"name": name, "address": address})
        with self.lock:
            self.values = validate({"devices": [*self.values["devices"], device]}, self.values)
            write_json(self.path, self.values)
        return device["id"]
