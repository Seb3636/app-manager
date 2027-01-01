"""Anbindung an das Ticketsystem des Cockpits (IT-Manager): POST /api/webtickets mit API-Key."""

import json
import urllib.error
import urllib.request

DAY = 86400


class TicketError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Aus dem POST würde ein GET, und der API-Key ginge an das Weiterleitungsziel.
    def redirect_request(self, *args):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _post(url, key, payload):
    """Liefert (Status, Antwort als dict)."""
    request = urllib.request.Request(
        f"{url}/api/webtickets",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-API-Key": key, "User-Agent": "app-manager"},
    )
    try:
        with _opener.open(request, timeout=20) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, body = error.code, error.read()
        if 300 <= status < 400:
            raise TicketError(f"Cockpit leitet um auf {error.headers.get('Location')}, bitte diese Adresse eintragen") from None
    except (OSError, ValueError) as error:
        raise TicketError(f"Cockpit nicht erreichbar: {getattr(error, 'reason', error)}") from error
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    return status, data if isinstance(data, dict) else {}


def create(config, short, details, priority="normal"):
    status, data = _post(
        config["url"], config["key"],
        {"short": short[:160], "details": details[:8000], "priority": priority, "name": "App-Manager"},
    )
    if status != 200 or "ticket" not in data:
        raise TicketError(f"Cockpit hat das Ticket abgelehnt ({status}): {data.get('detail', 'unerwartete Antwort')}")
    return data["ticket"]


def check(url, key):
    """Prüft Adresse und Key, ohne ein Ticket anzulegen: Ohne Kurzbeschreibung lehnt das Cockpit mit 400 ab."""
    status, data = _post(url, key, {})
    if status != 400 or "detail" not in data:
        raise TicketError(f"Prüfung fehlgeschlagen ({status}): {data.get('detail', 'das ist nicht das Cockpit')}")


def due(config, device, state, now):
    """Fällige automatische Tickets eines Geräts: [(Art, Pakete, Titel, Text, Priorität)]

    state['tickets'] merkt sich Gemeldetes, damit es je Störung nur ein Ticket gibt.
    """
    reported = state.setdefault("tickets", {"offline": None, "apps": {}})
    apps = {a["package"]: a for a in state.get("apps", [])}
    if state.get("online"):
        reported["offline"] = None
        # Erst vergessen, wenn das Problem wirklich weg ist, nicht schon bei einem neuen Versuch.
        reported["apps"] = {
            p: t for p, t in reported["apps"].items()
            if p in apps and apps[p]["status"] not in ("current", "excluded", "uncovered")
        }
    if not config["enabled"]:
        return []

    result = []
    since = state.get("offline_since")
    if config["offline_days"] and since and not reported["offline"] and now - since >= config["offline_days"] * DAY:
        days = int((now - since) // DAY)
        result.append((
            "offline", [], f"{device['name']}: seit {days} Tagen nicht erreichbar",
            f"Der App-Manager kann die Apps auf diesem Gerät nicht mehr aktualisieren.\n\n"
            f"Gerät: {device['name']} ({device['address']})\nLetzter Fehler: {state.get('error')}",
            "normal",
        ))
    new = [a for a in apps.values() if a["status"] == "rejected" and a["package"] not in reported["apps"]]
    if config["on_rejected"] and state.get("online") and new:
        lines = [f"- {a['name'] or a['package']} ({a['package']}): {a['message']}" for a in new]
        what = new[0]["name"] or new[0]["package"] if len(new) == 1 else f"{len(new)} Apps"
        result.append((
            "apps", [a["package"] for a in new], f"{device['name']}: Update von {what} nicht möglich",
            f"Android hat diese Updates abgelehnt.\n\nGerät: {device['name']} ({device['address']})\n\n" + "\n".join(lines),
            "low",
        ))
    return result
