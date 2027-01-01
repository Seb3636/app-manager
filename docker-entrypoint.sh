#!/bin/sh
# Der eingebundene Backup-Ordner gehört anfangs oft root. Danach läuft alles als Benutzer app.
set -e
[ ! -d /backup ] || chown app:app /backup || echo "Besitzer von /backup lässt sich nicht ändern" >&2
exec setpriv --reuid=app --regid=app --init-groups python3 -m app_manager
