"""Ende-zu-Ende mit nachgebautem adb/aapt und lokalem HTTP-Server."""

import datetime as dt
import functools
import gzip
import hashlib
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app_manager import core, tickets, web, worker
from app_manager.settings import Settings

FAKE_ADB = """#!/usr/bin/env python3
import json, os, sys
state_file = os.environ["FAKE_STATE"]
s = json.load(open(state_file))
a = sys.argv[1:]
if a[0] == "disconnect": sys.exit(0)
if a[0] == "connect": print("connected to " + a[1]); sys.exit(0)
if a[0] == "pair":
    if a[2] != "123456": sys.exit("error: protocol fault")
    print("Successfully paired to " + a[1]); sys.exit(0)
a = a[2:]
if a[0] == "get-state":
    if s["online"]: print("device")
    else: sys.exit("error: device offline")
elif a[0] == "root": print("restarting adbd as root" if s.get("rooted") else "ADB Root access is disabled by system setting")
elif a[0] == "reboot": s["rebooted"] = True; json.dump(s, open(state_file, "w"))
elif a[1] == "id": print("0" if s.get("rooted") else "2000")
elif a[1] == "setprop": s["port"] = a[3]; json.dump(s, open(state_file, "w"))
elif a[1] == "getprop" and a[2] == "persist.adb.tcp.port": print(s.get("port", ""))
elif a[1] == "getprop":
    print({"ro.build.version.sdk": "34", "ro.product.cpu.abilist": "arm64-v8a,armeabi-v7a"}[a[2]])
elif a[1] == "pm":
    for p, v in s["packages"].items():
        if "-3" not in a or p not in s["system"]: print(f"package:{p} versionCode:{v['code']}")
elif a[0] == "install":
    apk = json.load(open(a[-1]))
    s["attempts"].append(apk["code"])
    old = s["packages"][apk["package"]]
    ok = old["signer"] == apk["signer"]
    if ok: old["code"] = apk["code"]
    json.dump(s, open(state_file, "w"))
    if not ok: sys.exit("adb: failed to install x.apk: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]")
    print("Performing Streamed Install\\nSuccess")
"""

FAKE_AAPT = """#!/usr/bin/env python3
import json, sys
a = json.load(open(sys.argv[3]))
print(f"package: name='{a['package']}' versionCode='{a['code']}' versionName='1' x='y'")
print("sdkVersion:'21'")
"""


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def do_POST(self):
        """Verhält sich wie POST /api/webtickets im Cockpit."""
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        created = self.server.tickets
        if self.path != "/api/webtickets":
            status, body = 404, {"detail": "Not Found"}
        elif self.headers.get("X-API-Key") != "itw_test":
            status, body = 401, {"detail": "Ungültiger oder deaktivierter API-Key"}
        elif not data.get("short"):
            status, body = 400, {"detail": "Kurzbeschreibung fehlt"}
        elif self.server.ticket_limit:
            status, body = 429, {"detail": "Zu viele Meldungen"}
        else:
            created.append(data)
            status, body = 200, {"ok": True, "ticket": len(created), "attachments": 0}
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        # Der Index kommt wie bei den echten Repos gzip-komprimiert.
        if not self.path.endswith("index-v2.json"):
            return super().do_GET()
        body = gzip.compress(Path(self.translate_path(self.path)).read_bytes())
        self.send_response(200)
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class EndToEnd(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.www, self.data, bin_dir = (self.root / d for d in ("www", "data", "bin"))
        for d in (self.www / "repo", self.data, bin_dir):
            d.mkdir(parents=True)
        for name, body in (("adb", FAKE_ADB), ("aapt", FAKE_AAPT)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)

        handler = functools.partial(QuietHandler, directory=self.www)
        server = self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.tickets, server.ticket_limit = [], False
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

        self.state_file = self.root / "state.json"
        env = mock.patch.dict(os.environ, {
            "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_STATE": str(self.state_file),
            "GITHUB_API": self.url, "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1",
        })
        env.start()
        self.addCleanup(env.stop)
        self.versions = {}

    def device(self, packages, system=(), online=True):
        self.state_file.write_text(json.dumps({
            "online": online, "system": list(system), "attempts": [],
            "packages": {p: {"code": c, "signer": s} for p, (c, s) in packages.items()},
        }))

    @property
    def state(self):
        return json.loads(self.state_file.read_text())

    def code(self, package):
        return self.state["packages"][package]["code"]

    def publish(self, package, code, signer="A", beta=False, **manifest):
        body = json.dumps({"package": package, "code": code, "signer": signer}).encode()
        sha = hashlib.sha256(body).hexdigest()
        name = f"/{package}_{code}_{signer}.apk"
        (self.www / "repo" / name[1:]).write_bytes(body)
        version = {
            "file": {"name": name, "sha256": sha},
            "manifest": {"versionCode": code, "versionName": str(code), "signer": {"sha256": [signer]}, **manifest},
        }
        if beta:
            version["releaseChannels"] = ["Beta"]
        self.versions.setdefault(package, {"versions": {}})["versions"][sha] = version
        index = json.dumps({"packages": self.versions}).encode()
        (self.www / "repo/index-v2.json").write_bytes(index)
        jar = io.BytesIO()
        with zipfile.ZipFile(jar, "w") as z:
            z.writestr("entry.json", json.dumps(
                {"index": {"name": "/index-v2.json", "sha256": hashlib.sha256(index).hexdigest()}}))
        (self.www / "repo/entry.jar").write_bytes(jar.getvalue())

    def worker(self, **changes):
        settings = Settings(self.data)
        if not settings.get()["devices"]:
            settings.update({"devices": [{"name": "t", "address": "10.0.0.1"}], "repos": [self.url + "/repo/"]})
        settings.update(changes)
        return worker.Worker(settings, self.data)

    def run_once(self, install=True, packages=None, **changes):
        """Ein Lauf mit frischem Worker, also auch nach jedem Mal ein simulierter Neustart."""
        w = self.worker(**changes)
        w.run({"devices": None, "install": install, "packages": packages, "scheduled": True})
        self.events = [e["text"] for e in w.state["events"]]
        (self.status,) = w.state["devices"].values()
        self.apps = {a["package"]: a for a in self.status.get("apps", [])}
        return w.pending

    def cockpit(self, **changes):
        return {"enabled": True, "url": self.url, "key": "itw_test", "offline_days": 3, "on_rejected": True, **changes}

    def test_picks_newest_compatible_version(self):
        self.device({"a": (1, "A")})
        self.publish("a", 2)
        self.publish("a", 3, nativecode=["arm64-v8a"])
        self.publish("a", 4, nativecode=["x86"])
        self.publish("a", 5, usesSdk={"minSdkVersion": 35})
        self.publish("a", 6, beta=True)
        self.assertFalse(self.run_once())
        self.assertEqual(self.code("a"), 3)
        self.assertEqual((self.apps["a"]["installed"], self.apps["a"]["status"]), (3, "current"))

    def test_no_downgrade(self):
        self.device({"a": (9, "A")})
        self.publish("a", 2)
        self.run_once()
        self.assertEqual(self.state["attempts"], [])

    def test_check_only_then_single_app(self):
        self.device({"a": (1, "A"), "b": (1, "A"), "play": (1, "P")})
        self.publish("a", 2)
        self.publish("b", 2)
        self.run_once(install=False)
        self.assertEqual(self.state["attempts"], [])
        self.assertEqual({p: a["status"] for p, a in self.apps.items()}, {"a": "update", "b": "update", "play": "uncovered"})
        self.run_once(packages=["b"])
        self.assertEqual((self.code("a"), self.code("b")), (1, 2))

    def test_other_signer_is_used_and_remembered_without_ticket(self):
        self.device({"a": (1, "B")})
        self.publish("a", 3, "A")
        self.publish("a", 2, "B")
        for _ in range(2):
            self.run_once(tickets=self.cockpit())
        self.assertEqual(self.state["attempts"], [3, 2])
        self.assertEqual(self.apps["a"]["status"], "current")
        self.assertEqual(self.server.tickets, [])

    def test_rejected_update_creates_one_ticket_until_solved(self):
        self.device({"a": (1, "B")})
        self.publish("a", 2, "A")
        self.server.ticket_limit = True
        self.run_once(tickets=self.cockpit())
        self.assertEqual(self.apps["a"]["status"], "rejected")
        self.assertIn("Zu viele Meldungen", self.events[0])
        self.server.ticket_limit = False
        self.run_once()
        self.run_once(packages=["a"])  # erneuter Versuch, scheitert wieder
        self.assertEqual(self.state["attempts"], [2, 2])
        self.assertEqual(len(self.server.tickets), 1)
        self.assertIn("t: Update von a", self.server.tickets[0]["short"])
        self.device({"a": (2, "A")})  # neu installiert
        self.run_once()
        self.assertEqual(self.status["tickets"]["apps"], {})

    def test_offline_ticket_after_days(self):
        self.publish("a", 2)
        self.device({"a": (1, "A")}, online=False)
        self.assertTrue(self.run_once(tickets=self.cockpit()))
        self.assertEqual(self.server.tickets, [])
        path = self.data / "state.json"
        state = json.loads(path.read_text())
        next(iter(state["devices"].values()))["offline_since"] -= 3 * 86400
        path.write_text(json.dumps(state))
        for _ in range(2):
            self.run_once()
        self.assertEqual([t["short"] for t in self.server.tickets], ["t: seit 3 Tagen nicht erreichbar"])
        self.device({"a": (1, "A")})
        self.assertFalse(self.run_once())
        self.assertIsNone(self.status["tickets"]["offline"])

    def test_system_exclude_include(self):
        names = ("x.sys", "x.sys2", "x.ex", "x.a")
        for p in names:
            self.publish(p, 2)
        self.device({p: (1, "A") for p in names}, system=names[:2])
        self.run_once(exclude=["x.ex"], include=["x.sys2"])
        self.assertEqual([self.code(p) for p in names], [1, 2, 1, 2])
        self.assertEqual(self.apps["x.ex"]["status"], "excluded")

    def test_bad_checksum_is_not_installed(self):
        self.device({"a": (1, "A")})
        self.publish("a", 2)
        (self.www / "repo/a_2_A.apk").write_text("kaputt")
        self.assertTrue(self.run_once())
        self.assertEqual(self.state["attempts"], [])

    def test_broken_repo_is_retried(self):
        self.device({"a": (1, "A")})
        self.assertTrue(self.run_once())
        self.assertEqual(self.apps["a"]["status"], "error")

    def test_github_release(self):
        self.publish("x", 1)
        self.device({"x.g": (1, "A")})
        (self.www / "g-arm64.apk").write_text(json.dumps({"package": "x.g", "code": 7, "signer": "A"}))
        release = self.www / "repos/o/r/releases"
        release.mkdir(parents=True)
        (release / "latest").write_text(json.dumps({"assets": [
            {"id": i, "name": n, "browser_download_url": f"{self.url}/{n}"}
            for i, n in enumerate(["g-x86_64.apk", "g-arm64.apk", "g.zip"])]}))
        self.assertFalse(self.run_once(github=[{"package": "x.g", "repo": "o/r"}]))
        self.assertEqual(self.code("x.g"), 7)

    def test_ticket_connection_check(self):
        tickets.check(self.url, "itw_test")
        for url, key in ((self.url, "falsch"), (self.url + "/anders", "itw_test"), ("http://127.0.0.1:1", "x")):
            with self.assertRaises(tickets.TicketError):
                tickets.check(url, key)
        self.assertEqual(self.server.tickets, [])

    def test_web_api(self):
        self.device({"a": (1, "A")})
        self.publish("a", 2)
        w = self.worker()
        with mock.patch.dict(os.environ, {"APP_PASSWORD": "geheim"}):
            server = web.make_server(("127.0.0.1", 0), w.settings, w, self.data)
        for target in (server.serve_forever, w.loop):
            threading.Thread(target=target, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base, cookie = f"http://127.0.0.1:{server.server_port}", ""

        def call(path, data=None, content_type="application/json"):
            body = None if data is None else json.dumps(data).encode()
            request = urllib.request.Request(base + path, body, {"Content-Type": content_type, "Cookie": cookie})
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, response.read().decode(), response.headers
            except urllib.error.HTTPError as error:
                return error.code, error.read().decode(), error.headers

        self.assertEqual(call("/")[0], 200)
        self.assertEqual(call("/../core.py")[0], 404)
        for path in ("state", "settings", "run", "pair", "tickets", "tickets/test"):
            self.assertEqual(call(f"/api/{path}", {})[0], 401, path)
        self.assertEqual(call("/api/login", {"password": "falsch"})[0], 401)
        cookie = "am_session=99999999999.abc"
        self.assertEqual(call("/api/state")[0], 401)
        cookie = call("/api/login", {"password": "geheim"})[2]["Set-Cookie"].split(";")[0]
        self.assertEqual(call("/api/run", {}, "text/plain")[0], 415)

        status, body, _ = call("/api/settings", {"tickets": self.cockpit()})
        self.assertEqual(status, 200)
        self.assertNotIn("itw_test", body)
        call("/api/settings", {"tickets": self.cockpit(key="", offline_days=5)})
        self.assertEqual(w.settings.get()["tickets"]["key"], "itw_test")
        self.assertEqual(json.loads(call("/api/tickets", {"short": "Hallo"})[1]), {"ticket": 1})
        self.assertEqual(call("/api/settings", {"devices": [{"name": "x", "address": "-s evil"}]})[0], 400)

        call("/api/run", {"install": True})
        deadline = time.time() + 15
        while self.code("a") != 2 and time.time() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.code("a"), 2)

        good = {"name": "neu", "host": "10.0.0.2", "pair_port": "40000", "connect_port": "40001", "code": "123456"}
        self.assertEqual(call("/api/pair", {**good, "code": "654321"})[0], 502)
        self.assertIn("Root access is disabled", call("/api/pair", good)[1])
        self.state_file.write_text(json.dumps({**self.state, "rooted": True}))
        self.assertEqual(call("/api/pair", good)[0], 200)
        self.assertTrue(self.state["rebooted"])
        self.assertIn("10.0.0.2:5555", [d["address"] for d in w.settings.get()["devices"]])


class Units(unittest.TestCase):
    def test_choose_asset(self):
        def pick(names, abis, pattern=""):
            asset = core.choose_asset([{"name": n} for n in names], pattern, abis)
            return asset and asset["name"]

        names = ["app-x86.apk", "app-x86_64.apk", "app-armeabi-v7a.apk", "app-arm64-v8a.apk", "app.apk"]
        self.assertEqual(pick(names, ["arm64-v8a", "armeabi-v7a"]), "app-arm64-v8a.apk")
        self.assertEqual(pick(names, ["armeabi-v7a"]), "app-armeabi-v7a.apk")
        self.assertEqual(pick(names, ["x86"]), "app-x86.apk")
        self.assertEqual(pick(names[:3] + names[4:], ["arm64-v8a"]), "app.apk")
        self.assertIsNone(pick(["app-x86.apk"], ["arm64-v8a"]))
        self.assertEqual(pick(["a-foss.apk", "a-gms.apk"], ["arm64-v8a"], "gms"), "a-gms.apk")

    def test_next_run(self):
        now = dt.datetime(2027, 1, 31, 4, 0)
        self.assertEqual(worker.next_run("04:00", now), dt.datetime(2027, 2, 1, 4, 0))
        self.assertEqual(worker.next_run("04:01", now), dt.datetime(2027, 1, 31, 4, 1))


if __name__ == "__main__":
    unittest.main()
