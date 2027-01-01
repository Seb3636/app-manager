# app-manager

Docker-Container, der die Apps auf LineageOS-Geräten im lokalen Netz aktuell hält.
Er verbindet sich einmal täglich per ADB mit jedem Gerät, vergleicht die installierten Apps mit
F-Droid-Repos und GitHub-Releases und installiert neuere Versionen ohne Rückfrage am Gerät.
Root wird nur einmalig für den festen ADB-Port gebraucht.

Beim Einlesen des F-Droid-Index braucht der Container kurzzeitig rund 700 MB RAM. Der erste Lauf
dauert einige Minuten, weil der IzzyOnDroid-Server langsam liefert.

## Einrichtung

### 1. Container starten

```bash
cp config.example.yml config.yml
```

In `config.yml` die IP-Adressen der Geräte eintragen (am besten im Router fest vergeben), dann:

```bash
docker compose up -d --build
```

### 2. Gerät vorbereiten (je Gerät einmal)

Auf dem Gerät: Einstellungen > Über das Telefon > siebenmal auf "Build-Nummer" tippen.
Danach in den Entwickleroptionen **USB-Debugging**, **Rooted debugging** und
**Debugging über WLAN** einschalten.

Android wechselt den WLAN-Debugging-Port immer wieder. Deshalb wird einmalig der feste Port 5555
gesetzt. Unter "Debugging über WLAN" > "Gerät mit Kopplungscode koppeln" stehen Kopplungsport und
Code, auf der Seite davor der Verbindungsport.

```bash
docker compose exec app-manager adb pair 192.168.1.50:KOPPLUNGSPORT
```

```bash
docker compose exec app-manager adb connect 192.168.1.50:VERBINDUNGSPORT
```

```bash
docker compose exec app-manager adb -s 192.168.1.50:VERBINDUNGSPORT root
```

`adb root` trennt die Verbindung kurz. Den `connect`-Befehl also wiederholen, dann:

```bash
docker compose exec app-manager adb -s 192.168.1.50:VERBINDUNGSPORT shell setprop persist.adb.tcp.port 5555
```

Gerät neu starten. "Rooted debugging" und "Debugging über WLAN" können danach wieder aus,
USB-Debugging muss an bleiben.

### 3. Testen

```bash
docker compose exec app-manager python3 /app/updater.py --once --dry-run
```

Fragt das Gerät nach der Freigabe, "Immer zulassen" ankreuzen. Der Befehl zeigt verfügbare
Updates, ohne etwas zu installieren. Ohne `--dry-run` wird sofort aktualisiert.

## Was aktualisiert wird

- Selbst installierte Apps, die in einem der `repos` oder unter `github` stehen.
  System-Apps nur, wenn sie unter `include` genannt sind.
- Nur neuere, zum Gerät passende Versionen (Android-Version, CPU). Betas der Repos werden übersprungen.
- Es werden keine neuen Apps installiert und keine entfernt.

Apps ohne Quelle, etwa aus dem Play Store, listet das Log unter "Ohne Quelle". Gibt es dafür
GitHub-Releases, lassen sie sich unter `github` eintragen. LineageOS selbst wird nicht aktualisiert.

Nicht erreichbare Geräte werden alle `retry_minutes` erneut versucht. Eine App, die gerade
benutzt wird, schließt sich beim Update.

Lehnt Android eine APK ab, wird sie 7 Tage lang nicht erneut versucht, bei fremder Signatur
30 Tage. Zum Zurücksetzen `/data/failures.json` im Container löschen.

Nach Änderungen an der `config.yml`:

```bash
docker compose restart
```

Log ansehen:

```bash
docker compose logs -f
```

## Sicherheit

- Port 5555 ist im ganzen WLAN erreichbar. Zugriff bekommt nur, wessen Schlüssel am Gerät
  bestätigt wurde. In fremden Netzen ist der Port trotzdem offen; wer das nicht will, schaltet
  USB-Debugging unterwegs aus.
- Das Volume `data` enthält den ADB-Schlüssel. Wer ihn hat, kontrolliert die Geräte.
- Downloads laufen über HTTPS und werden gegen die Prüfsumme der Quelle geprüft, sofern sie eine
  nennt. Die Signatur des Repo-Index selbst wird nicht geprüft. Den Schutz liefert Android: Ein
  Update wird nur angenommen, wenn es mit demselben Schlüssel signiert ist wie die installierte App.

## Tests

```bash
python3 -m unittest discover -s tests
```

Benötigt PyYAML, aber kein Gerät: `adb` und `aapt` werden nachgebildet.
