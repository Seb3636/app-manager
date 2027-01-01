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
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import updater

FAKE_ADB = """#!/usr/bin/env python3
import json, os, sys
state_file = os.environ["FAKE_STATE"]
s = json.load(open(state_file))
a = sys.argv[1:]
if a[0] in ("connect", "disconnect"): sys.exit(0)
a = a[2:]
if a[0] == "get-state":
    if s["online"]: print("device")
    else: sys.exit("error: device offline")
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
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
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

    def run_once(self, extra=""):
        path = self.root / "config.yml"
        path.write_text(f"devices: [{{name: t, address: 10.0.0.1}}]\nrepos: ['{self.url}/repo/']\n{extra}")
        config = updater.load_config(path)
        return updater.run(config, self.data, config.devices)

    def test_picks_newest_compatible_version(self):
        self.device({"a": (1, "A")})
        self.publish("a", 2)
        self.publish("a", 3, nativecode=["arm64-v8a"])
        self.publish("a", 4, nativecode=["x86"])
        self.publish("a", 5, usesSdk={"minSdkVersion": 35})
        self.publish("a", 6, beta=True)
        self.assertEqual(self.run_once(), [])
        self.assertEqual(self.code("a"), 3)

    def test_no_downgrade(self):
        self.device({"a": (9, "A")})
        self.publish("a", 2)
        self.run_once()
        self.assertEqual(self.state["attempts"], [])

    def test_falls_back_to_other_signer_and_remembers(self):
        self.device({"a": (1, "B")})
        self.publish("a", 3, "A")
        self.publish("a", 2, "B")
        self.run_once()
        self.assertEqual(self.code("a"), 2)
        self.run_once()
        self.assertEqual(self.state["attempts"], [3, 2])

    def test_system_exclude_include_dry_run(self):
        for p in ("sys", "sys2", "ex", "a"):
            self.publish(p, 2)
        self.device({p: (1, "A") for p in ("sys", "sys2", "ex", "a")}, system=["sys", "sys2"])
        extra = "exclude: [ex]\ninclude: [sys2]\n"
        self.run_once(extra + "dry_run: true")
        self.assertEqual(self.state["attempts"], [])
        self.run_once(extra)
        self.assertEqual([self.code(p) for p in ("sys", "sys2", "ex", "a")], [1, 2, 1, 2])

    def test_bad_checksum_is_not_installed(self):
        self.device({"a": (1, "A")})
        self.publish("a", 2)
        (self.www / "repo/a_2_A.apk").write_text("kaputt")
        self.assertEqual(len(self.run_once()), 1)
        self.assertEqual(self.state["attempts"], [])

    def test_offline_device_and_broken_repo_are_retried(self):
        self.publish("a", 2)
        self.device({"a": (1, "A")}, online=False)
        self.assertEqual(len(self.run_once()), 1)
        self.device({"a": (1, "A")})
        (self.www / "repo/entry.jar").unlink()
        self.assertEqual(len(self.run_once()), 1)

    def test_github_release(self):
        self.publish("x", 1)
        self.device({"g": (1, "A")})
        (self.www / "g-arm64.apk").write_text(json.dumps({"package": "g", "code": 7, "signer": "A"}))
        release = self.www / "repos/o/r/releases"
        release.mkdir(parents=True)
        (release / "latest").write_text(json.dumps({"assets": [
            {"id": i, "name": n, "browser_download_url": f"{self.url}/{n}"}
            for i, n in enumerate(["g-x86_64.apk", "g-arm64.apk", "g.zip"])]}))
        self.assertEqual(self.run_once("github: [{package: g, repo: o/r}]"), [])
        self.assertEqual(self.code("g"), 7)


class Units(unittest.TestCase):
    def test_choose_asset(self):
        def pick(names, abis, pattern=""):
            asset = updater.choose_asset([{"name": n} for n in names], pattern, abis)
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
        self.assertEqual(updater.next_run("04:00", now), dt.datetime(2027, 2, 1, 4, 0))
        self.assertEqual(updater.next_run("04:01", now), dt.datetime(2027, 1, 31, 4, 1))

    def test_example_config_is_valid(self):
        config = updater.load_config(Path(__file__).resolve().parent.parent / "config.example.yml")
        self.assertEqual(config.devices[0]["address"], "192.168.1.50:5555")


if __name__ == "__main__":
    unittest.main()
