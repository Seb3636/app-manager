# app-manager

Docker-Container mit Weboberfläche, der die Apps auf LineageOS-Geräten im lokalen Netz aktuell hält.
Er verbindet sich einmal täglich per ADB mit jedem Gerät, vergleicht die installierten Apps mit
F-Droid-Repos und GitHub-Releases und installiert neuere Versionen ohne Rückfrage am Gerät.
Bei Problemen legt er auf Wunsch ein Ticket im Cockpit (IT-Manager) an. Außerdem ist er selbst eine
F-Droid-Paketquelle für eigene Apps.

## Start

```bash
docker compose up -d --build
```

Die Oberfläche läuft auf `http://<host>:8096`. Ist in `.env` kein `APP_PASSWORD` gesetzt, steht das
erzeugte Passwort im Log:

```bash
docker compose logs | grep "Initiales Passwort"
```

Beim Einlesen des F-Droid-Index braucht der Container kurzzeitig rund 700 MB RAM. Der erste Lauf
dauert einige Minuten, weil der IzzyOnDroid-Server langsam liefert.

## Geräte einrichten

Dem Gerät im Router eine feste IP-Adresse geben. Am Gerät unter Einstellungen > Über das Telefon
siebenmal auf "Build-Nummer" tippen. In der Oberfläche **Neues Gerät koppeln** wählen und den
Schritten folgen. Root wird nur dabei gebraucht: Android wechselt den WLAN-Debugging-Port immer
wieder, deshalb setzt der App-Manager einmalig den festen ADB-Port 5555 und startet das Gerät neu.

Danach können "Rooted debugging" und "Debugging über WLAN" wieder aus, USB-Debugging muss an bleiben.
Beim ersten Zugriff fragt das Gerät nach der Freigabe; "Immer zulassen" ankreuzen.

Hat ein Gerät den festen Port schon, reicht **Mit IP-Adresse hinzufügen**.

## Tickets im Cockpit

1. Im Cockpit unter "API & Widgets" > "Website-Ticket-APIs" eine API anlegen. Ihr Name und Kunde
   stehen später am Ticket.
2. Im App-Manager unter Einstellungen > Tickets im Cockpit Adresse und API-Key eintragen.
   "Verbindung prüfen" testet beides, ohne ein Ticket anzulegen.

Automatische Tickets entstehen, wenn ein Gerät mehrere Tage nicht erreichbar ist (Standard: 3) oder
Android ein Update ablehnt. Je Störung gibt es nur ein Ticket. Von Hand lassen sich Tickets auf der
Geräteseite anlegen. Die Schnittstelle des Cockpits kann nur anlegen: Erledigt wird das Ticket dort,
auch wenn das Problem inzwischen behoben ist. Sie nimmt höchstens 10 Tickets pro Stunde an; was nicht
durchkommt, versucht der nächste Lauf erneut.

## Eigene F-Droid-Paketquelle

Unter **Paketquelle** lassen sich eigene APKs hochladen. Apps aus GitHub-Releases (Einstellungen >
Quellen) kommen auf Wunsch automatisch dazu, jeweils mit dem neuesten Release. Handys können die Quelle
in F-Droid hinzufügen; der App-Manager selbst nutzt sie auch für die Updates per ADB.

1. Im Reverse Proxy eine HTTPS-Adresse auf Port 8096 leiten. Es genügt der Pfad `/fdroid/repo/`, dann
   bleibt die Verwaltung im eigenen Netz. HTTPS ist Pflicht, die F-Droid-App verweigert HTTP.
2. Unter Einstellungen > Eigene Paketquelle diese Adresse eintragen, nach Bedarf mit Passwort.
3. Unter Paketquelle den QR-Code mit dem Handy scannen oder den Link in F-Droid einfügen.

Ohne Passwort kann jeder, der die Adresse erreicht, die Apps herunterladen. Mit Passwort meldet sich
F-Droid als Benutzer `fdroid` an; der Proxy muss den `Authorization`-Header durchlassen.

Die Quelle liefert nur das Indexformat v2. F-Droid und andere Clients müssen es unterstützen; ganz alte
Versionen kennen nur v1. Der Index ist mit einem eigenen Schlüssel im Volume `data` signiert. Geht er
verloren, müssen alle Handys die Quelle neu hinzufügen, also **das Volume sichern**.

Läuft auch die Verwaltung über den Proxy, muss er für große APKs entsprechende Uploads erlauben
(bei nginx `client_max_body_size`).

## Was aktualisiert wird

- Selbst installierte Apps, die in einem der Repos oder unter den GitHub-Apps stehen.
  System-Apps nur, wenn sie in den Einstellungen genannt sind.
- Nur neuere, zum Gerät passende Versionen (Android-Version, CPU). Betas der Repos werden übersprungen.
- Es werden keine neuen Apps installiert und keine entfernt. LineageOS selbst wird nicht aktualisiert.

Apps ohne Quelle, etwa aus dem Play Store, erscheinen als "Ohne Quelle". Gibt es dafür
GitHub-Releases, lassen sie sich in den Einstellungen eintragen.

Eine App, die gerade benutzt wird, schließt sich beim Update. Lehnt Android eine APK ab, wird sie
7 Tage lang nicht erneut versucht, bei fremder Signatur 30 Tage. "Erneut versuchen" hebt das auf.

## Sicherheit

- Wer sich anmelden kann, kann Apps auf den Geräten installieren. Die Oberfläche spricht nur HTTP;
  außerhalb des eigenen Netzes gehört sie hinter einen Reverse Proxy mit HTTPS.
- Port 5555 der Geräte ist im ganzen WLAN erreichbar. Zugriff bekommt nur, wessen Schlüssel am Gerät
  bestätigt wurde. In fremden Netzen ist der Port trotzdem offen; wer das nicht will, schaltet
  USB-Debugging unterwegs aus.
- Das Volume `data` enthält ADB-Schlüssel, Passwörter, API-Key und den Schlüssel der Paketquelle im Klartext.
- Downloads werden gegen die Prüfsumme der Quelle geprüft, sofern sie eine nennt. Die Signatur des
  Repo-Index selbst wird nicht geprüft. Den Schutz liefert Android: Ein Update wird nur angenommen,
  wenn es mit demselben Schlüssel signiert ist wie die installierte App.

## Aufbau

```
app_manager/core.py      Quellen, ADB, Kopplung
app_manager/worker.py    Zeitplan, Prüfen und Installieren
app_manager/repo.py      Eigene Paketquelle mit signiertem Index
app_manager/tickets.py   Ticket-API des Cockpits
app_manager/settings.py  Einstellungen (/data/settings.json)
app_manager/web.py       Anmeldung und JSON-API
app_manager/static/      Oberfläche, ohne Build-Schritt
```

Tests, ohne Gerät (gebraucht werden nur Python und openssl):

```bash
python3 -m unittest discover -s tests
```
