import logging
import os
import signal
import sys
import threading
from pathlib import Path

from .backup import apply_pending
from .settings import Settings
from .web import make_server
from .worker import Worker


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    os.umask(0o077)  # unter /data liegen Passwort, API-Key und ADB-Schlüssel
    data_dir = Path(os.environ.get("DATA", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    apply_pending(data_dir)
    settings = Settings(data_dir)
    worker = Worker(settings, data_dir)
    server = make_server(("", int(os.environ.get("PORT", "8096"))), settings, worker, data_dir)
    worker.repo.prepare()
    worker.backup.prepare()
    worker.request()  # beim Start nur prüfen, installiert wird nach Zeitplan
    threading.Thread(target=worker.loop, daemon=True).start()
    logging.info("Weboberfläche auf Port %s", server.server_port)
    server.serve_forever()


main()
