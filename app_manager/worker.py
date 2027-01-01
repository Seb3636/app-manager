"""Hintergrundarbeit: prüft und aktualisiert Geräte nach Zeitplan oder auf Zuruf."""

import copy
import datetime as dt
import logging
import tempfile
import threading
import time
from collections import deque

from . import tickets
from .core import (
    Device, DeviceError, InstallError, Sources, best_per_signer, download, read_json, write_json,
)
from .backup import Backup
from .repo import Repo

log = logging.getLogger("app-manager")

DAY = 86400
SIGNER_RETRY = 30 * DAY  # App ist mit einem anderen Schlüssel signiert
FAILURE_RETRY = 7 * DAY  # Gerät hat genau diese APK abgelehnt
MAX_EVENTS = 200


class Failures:
    """Merkt sich abgelehnte APKs, damit sie nicht jede Nacht neu geladen werden."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        now = time.time()
        self.items = {k: v for k, v in read_json(path, {}).items() if isinstance(v, dict) and v["until"] > now}

    @staticmethod
    def _key(device_id, candidate, part):
        return f"{device_id}|{candidate.package}|{part}"

    def signer_blocked(self, device_id, candidate):
        return self._key(device_id, candidate, candidate.signer) in self.items

    def message(self, device_id, candidate):
        return self.items.get(self._key(device_id, candidate, candidate.key), {}).get("message")

    def add(self, device_id, candidate, message):
        if "INSUFFICIENT_STORAGE" in message:
            return
        wrong_signer = "UPDATE_INCOMPATIBLE" in message
        part = candidate.signer if wrong_signer else candidate.key
        until = time.time() + (SIGNER_RETRY if wrong_signer else FAILURE_RETRY)
        with self.lock:
            self.items[self._key(device_id, candidate, part)] = {"until": until, "message": message}
            write_json(self.path, self.items)

    def forget(self, device_id, package=None):
        prefix = f"{device_id}|{package}|" if package else f"{device_id}|"
        with self.lock:
            self.items = {k: v for k, v in self.items.items() if not k.startswith(prefix)}
            write_json(self.path, self.items)


def evaluate(device_id, candidates, installed, device, failures):
    """Liefert (Status, neuere installierbare Versionen, Meldung)."""
    usable = [c for c in candidates if not failures.signer_blocked(device_id, c)]
    newer = best_per_signer(usable, installed, device)
    open_ = [c for c in newer if not failures.message(device_id, c)]
    if open_:
        return "update", open_, ""
    if newer:
        return "rejected", [], failures.message(device_id, newer[0])
    # Ist ein Schlüssel ausgeschlossen, gehört die App zu einer anderen Quelle. Das ist nur dann
    # ein Problem, wenn gar keine passende Quelle übrig bleibt.
    if not usable and best_per_signer(candidates, installed, device):
        return "rejected", [], (
            "Die installierte App ist mit einem anderen Schlüssel signiert. "
            "Zum Aktualisieren muss sie deinstalliert und aus dieser Quelle neu installiert werden."
        )
    return "current", [], ""


def next_run(schedule, now):
    hour, minute = map(int, schedule.split(":"))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target if target > now else target + dt.timedelta(days=1)


class Worker:
    def __init__(self, settings, data_dir):
        self.settings = settings
        self.repo = Repo(settings, data_dir)
        self.backup = Backup(settings, self.repo, data_dir)
        self.data_dir = data_dir
        self.failures = Failures(data_dir / "failures.json")
        self.state_path = data_dir / "state.json"
        self.state = {"devices": {}, "events": [], "sources": {}, "backup": {}, **read_json(self.state_path, {})}
        self.busy = None
        self.jobs = deque()
        self.wake = threading.Condition(threading.RLock())  # schützt state, busy und jobs
        self.pending = set()  # nach dem geplanten Lauf noch offene Geräte
        self.retry_at = None
        self._plan()

    def _plan(self):
        values, now = self.settings.get(), dt.datetime.now()
        self.schedules = (values["schedule"], values["backup"]["schedule"])
        self.due, self.backup_due = (next_run(s, now) for s in self.schedules)

    # --- für die Weboberfläche

    def snapshot(self):
        with self.wake:
            return {
                **copy.deepcopy(self.state), "busy": self.busy, "queued": len(self.jobs),
                "next_run": self.due.timestamp(), "next_backup": self.backup_due.timestamp(),
                "retry_at": self.retry_at.timestamp() if self.retry_at else None,
            }

    def request(self, device_ids=None, install=False, packages=None):
        self._enqueue({"devices": device_ids, "install": install, "packages": packages, "scheduled": False})

    def request_backup(self):
        self._enqueue({"backup": True})

    def _enqueue(self, job):
        with self.wake:
            if job not in self.jobs:
                self.jobs.append(job)
                self.wake.notify_all()

    def event(self, level, text, device=None):
        log.log({"error": logging.ERROR, "warn": logging.WARNING}.get(level, logging.INFO),
                "%s%s", f"[{device}] " if device else "", text)
        with self.wake:
            # Dauerhafte Fehler nicht bei jeder Wiederholung neu eintragen.
            if level in ("warn", "error") and any(
                (e["text"], e["device"]) == (text, device) and time.time() - e["time"] < DAY / 2
                for e in self.state["events"]
            ):
                return
            self.state["events"].insert(0, {"time": time.time(), "level": level, "device": device, "text": text})
            del self.state["events"][MAX_EVENTS:]

    def settings_changed(self):
        """Entfernte Geräte vergessen und den Zeitplan übernehmen."""
        settings = self.settings.get()
        known = {d["id"] for d in settings["devices"]}
        with self.wake:
            for device_id in set(self.state["devices"]) - known:
                del self.state["devices"][device_id]
                self.failures.forget(device_id)
            self.pending &= known
            if (settings["schedule"], settings["backup"]["schedule"]) != self.schedules:
                self._plan()
            self._save()
            self.wake.notify_all()

    def create_ticket(self, short, details, priority, device=None):
        number = tickets.create(self.settings.get()["tickets"], short, details, priority)
        self.event("info", f"Ticket #{number} angelegt: {short}", device)
        with self.wake:
            self._save()
        return number

    def _save(self):
        write_json(self.state_path, self.state)

    # --- Schleife

    def _next_job(self):
        with self.wake:
            while True:
                now = dt.datetime.now()
                settings = self.settings.get()
                if now >= self.backup_due:
                    self.backup_due = next_run(self.schedules[1], now)
                    if settings["backup"]["enabled"]:
                        return {"backup": True}
                if now >= self.due:
                    self.due = next_run(self.schedules[0], now)
                    self.retry_at = None
                    return {"devices": None, "install": settings["auto_update"], "packages": None, "scheduled": True}
                if self.jobs:
                    return self.jobs.popleft()
                if self.retry_at and now >= self.retry_at:
                    self.retry_at = None
                    if self.pending:
                        return {"devices": sorted(self.pending), "install": settings["auto_update"],
                                "packages": None, "scheduled": True}
                # Höchstens eine Minute, damit Uhrumstellungen nicht stören.
                self.wake.wait(60 if not self.retry_at else max(1, min(60, (self.retry_at - now).total_seconds())))

    def loop(self):
        while True:
            job = self._next_job()
            try:
                if job.get("backup"):
                    self.run_backup()
                else:
                    self.run(job)
            except Exception as error:
                log.exception("Lauf abgebrochen")
                self.event("error", f"Lauf abgebrochen: {error}")
            finally:
                with self.wake:
                    self.busy = None

    def _progress(self, text):
        with self.wake:
            self.busy = text

    def run_backup(self):
        status = {"last_run": time.time()}
        try:
            name, size, errors = self.backup.run(self._progress)
            error = "; ".join(f"{k}: {v}" if not v.startswith(k) else v for k, v in errors.items())
            status |= {"name": name, "size": size}
        except Exception as problem:
            log.exception("Backup fehlgeschlagen")
            error = str(problem)
        ticket = self.state["backup"].get("ticket")
        if error:
            self.event("error", f"Backup fehlgeschlagen: {error}")
            config = self.settings.get()["tickets"]
            if config["enabled"] and config["on_backup"] and not ticket:
                try:
                    ticket = self.create_ticket("App-Manager: Backup fehlgeschlagen", error, "normal")
                except tickets.TicketError as problem:
                    self.event("error", str(problem))
        else:
            self.event("ok", f"Backup {name} gespeichert")
            status["last_success"], ticket = status["last_run"], None
        with self.wake:
            self.state["backup"] = {"last_success": self.state["backup"].get("last_success"), **status,
                                    "error": error or None, "ticket": ticket}
            self._save()

    def run(self, job):
        settings = self.settings.get()
        devices = [d for d in settings["devices"] if job["devices"] is None or d["id"] in job["devices"]]
        if job["devices"] is None:
            self._sync_repo(settings)
        if not devices:
            return
        self._progress("Quellen werden geladen")
        sources = Sources(settings["repos"], settings["github"], self.data_dir, self.repo.sources())
        with self.wake:
            self.state["sources"] = {
                r: {"error": sources.errors.get(r), "time": time.time()} for r in settings["repos"]
            }
        for repo, error in sources.errors.items():
            self.event("error", f"Repo {repo} nicht lesbar: {error}")
        for entry in devices:
            complete = self._device(entry, job, settings, sources)
            with self.wake:
                if job["scheduled"]:
                    (self.pending.discard if complete else self.pending.add)(entry["id"])
                    if self.pending:
                        self.retry_at = dt.datetime.now() + dt.timedelta(minutes=settings["retry_minutes"])
                self._save()

    def _sync_repo(self, settings):
        """GitHub-Apps in die eigene Paketquelle übernehmen; abgeschaltet heißt: wieder entfernen."""
        config = settings["repo"]
        apps = settings["github"] if config["enabled"] and config["github"] else []
        self._progress("Paketquelle wird abgeglichen")
        self.repo.sync_github(apps, Sources([], apps, self.data_dir), self._progress, self.event)
        with self.wake:
            self._save()

    def _device(self, entry, job, settings, sources):
        """Liefert True, wenn das Gerät vollständig abgearbeitet wurde."""
        device_id, name = entry["id"], entry["name"]
        self._progress(f"{name}: verbinden")
        with self.wake:
            state = copy.deepcopy(self.state["devices"].get(device_id, {}))
        was_online, now = state.get("online"), time.time()
        state["checked"] = now
        complete = not sources.errors
        try:
            device = Device(name, entry["address"])
            state |= {"online": True, "last_seen": now, "offline_since": None, "error": None,
                      "sdk": device.sdk, "abi": device.abis[0]}
            packages = device.packages(set(settings["include"]))
            apps = []
            for package in sorted(packages):
                app = self._app(entry, device, package, packages[package], job, settings, sources)
                complete &= app["status"] != "error"
                apps.append(app)
            state["apps"] = apps
        except DeviceError as error:
            state |= {"online": False, "error": str(error), "offline_since": state.get("offline_since") or now}
            complete = False
            if was_online is not False:
                self.event("warn", f"Nicht erreichbar: {error}", name)
        self._tickets(entry, state, settings["tickets"])
        with self.wake:
            # Kann während des Laufs gelöscht worden sein.
            if any(d["id"] == device_id for d in self.settings.get()["devices"]):
                self.state["devices"][device_id] = state
        return complete

    def _app(self, entry, device, package, installed, job, settings, sources):
        app = {
            "package": package, "name": sources.name(package), "installed": installed,
            "installed_name": sources.version_name(package, installed),
            "available": None, "available_name": "", "message": "",
        }
        if package in settings["exclude"]:
            return app | {"status": "excluded"}
        if not sources.covers(package):
            # Bei einem Repo-Ausfall ist unklar, ob es wirklich keine Quelle gibt.
            return app | {"status": "error", "message": "Repo nicht lesbar"} if sources.errors \
                else app | {"status": "uncovered"}
        try:
            candidates = sources.candidates(package, device)
            selected = job["packages"] is None or package in job["packages"]
            if job["packages"] and selected:
                self.failures.forget(entry["id"], package)  # ausdrücklich angefordert: neu versuchen
            status, newer, message = evaluate(entry["id"], candidates, installed, device, self.failures)
            if newer and job["install"] and selected:
                label = app["name"] or package
                storage = ""
                for candidate in newer:
                    self._progress(f"{entry['name']}: {label} wird aktualisiert")
                    with tempfile.NamedTemporaryFile(dir=sources.cache_dir, suffix=".apk") as tmp:
                        download(candidate.url, tmp.name, candidate.sha256)
                        try:
                            device.install(tmp.name)
                        except InstallError as error:
                            self.failures.add(entry["id"], candidate, str(error))
                            storage = str(error) if "INSUFFICIENT_STORAGE" in str(error) else storage
                            log.warning("[%s] %s %s abgelehnt: %s", entry["name"], package, candidate.version_code, error)
                            continue  # eventuell passt die Signatur einer anderen Quelle
                    self.event("ok", f"{label} auf {candidate.version_name} aktualisiert", entry["name"])
                    return app | {"installed": candidate.version_code, "installed_name": candidate.version_name,
                                  "status": "current"}
                status, newer, message = evaluate(entry["id"], candidates, installed, device, self.failures)
                message = message or storage
                if status == "rejected" or storage:
                    self.event("warn", f"{label} nicht aktualisiert: {message}", entry["name"])
            if newer:
                app |= {"available": newer[0].version_code, "available_name": newer[0].version_name}
            return app | {"status": status, "message": message}
        except DeviceError:
            raise
        except Exception as error:
            self.event("error", f"{package}: {error}", entry["name"])
            return app | {"status": "error", "message": str(error)}

    def _tickets(self, entry, state, config):
        for kind, packages, short, details, priority in tickets.due(config, entry, state, time.time()):
            try:
                number = self.create_ticket(short, details, priority, entry["name"])
            except tickets.TicketError as error:  # nächster Lauf versucht es wieder
                self.event("error", str(error), entry["name"])
                continue
            if kind == "offline":
                state["tickets"]["offline"] = number
            else:
                state["tickets"]["apps"] |= dict.fromkeys(packages, number)
