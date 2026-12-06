# Brickwart

Selbst gehostete Verwaltung für LEGO®-Sammlungen: Sets, Teile, Minifiguren, Fehlteile und Wunschliste in einer App,
aufgeteilt in beliebig viele Sammlungen. Ein Docker-Container, die Daten liegen in einer SQLite-Datei.
Die Oberfläche ist deutsch. Bis Dezember 2026 hieß das Projekt BrickVault.

[![Tests und Image](https://github.com/Qu3ntyn83/Brickwart/actions/workflows/ci.yml/badge.svg)](https://github.com/Qu3ntyn83/Brickwart/actions/workflows/ci.yml)
[![Lizenz: MIT](https://img.shields.io/badge/Lizenz-MIT-blue.svg)](LICENSE)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-unterst%C3%BCtzen-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/quentyn83)

![Set-Übersicht mit Sammlungen, Filtern und Zustand je Set](docs/sets.webp)

| Set mit Feldern und Minifiguren | Wunschliste mit Händlerpreisen |
|---|---|
| ![Set-Ansicht](docs/set.webp) | ![Wunschliste](docs/wunsch.webp) |

Die Bilder zeigen eine Beispielsammlung.

## Funktionen

- Sets in beliebig vielen Sammlungen (anlegen, umbenennen, löschen unter Verwaltung), einzeln oder mehrere auf einmal verschieben
- Teileliste je Set mit Fehl- und Defektmengen
- Minifiguren mit fig-ID verlinkt, mit einem Klick komplett oder fehlend; ihre Einzelteile lassen sich einzeln markieren
- Frei definierbare Felder je Set (Auswahl, Zahl, Text, Häkchen), verwaltet unter Verwaltung; vorbelegt mit Set-Status, Anleitung, Anleitungsheften, Anleitungs-Ordner, Exemplar und Behalten
- Händlerpreise in der Wunschliste: je Wunsch die zwei günstigsten Neuware-Angebote vom Preisvergleich Brickfact, optional, täglich abgerufen, nur für Angemeldete sichtbar (siehe unten)
- Set hinzufügen direkt im Hauptmenü; mit dem Schalter „Mehrere Sets nacheinander hinzufügen“ bleibt das Formular samt Sammlung, Feldern, Tags, Kaufdatum und Händler für das nächste Set stehen
- Teilelisten im Set und an der Minifigur wahlweise als Kacheln oder als Tabelle, per Klick auf den Spaltenkopf sortierbar
- Felder als Spalten und Filter in der Set-Liste, für mehrere Sets auf einmal setzbar
- Zustand wird berechnet: Fehlt ein Teil, ist die Figur unvollständig und damit das Set. „Komplett“ gilt erst, wenn der Set-Status als geprüft zählt
- Mehrfach vorhandene Sets bekommen automatisch eine Exemplar-Nummer (#1, #2 …)
- Bauanleitung verlinkt auf lego.com
- Wunschliste mit „Gekauft“: Set wandert mit Inventar in die gewählte Sammlung
- EOL-Datum je Wunsch (automatisch aus einer Community-Liste oder selbst eingetragen), farblich markiert ab 6 Monaten vor dem Auslaufen
- Raster- oder Tabellenansicht für Sets, Minifiguren und Wunschliste
- Helles und dunkles Design, umschaltbar
- Sets anderer Hersteller (ohne Teileliste)
- Fehlteile über alle Sammlungen, Export als CSV und BrickLink-Wanted-List
- Statistik je Sammlung und gesamt: Bestand, Zustand, Kaufpreise, Marktwert, Jahrgänge, Themen
- Marktwerte von BrickLink (optional, mit eigenen API-Zugangsdaten)
- Ersatz für Fehlteile in den eigenen Sammlungen suchen
- Verlauf mit „Rückgängig“ für jede Änderung, auch für gelöschte Sets
- Tägliche automatische Sicherung
- Minifiguren-Sammelalbum anbindbar (Adresse unter Verwaltung; liest dessen Bestand, das Album bleibt eine eigene App)
- Katalog aus den öffentlichen Rebrickable-CSV-Downloads, kein API-Key, keine API-Abrufe

## Installation

Ein Container, kein Datenbankserver: Die Daten liegen als SQLite-Datei im Bind-Mount `./data`.

### 1. App starten

```bash
sudo git clone https://github.com/Qu3ntyn83/Brickwart.git /opt/brickwart && cd /opt/brickwart
sudo cp .env.example .env && sudo nano .env             # APP_PASSWORD setzen
sudo mkdir -p data && sudo chown -R 1000:1000 data
sudo docker compose pull && sudo docker compose up -d
curl -s http://localhost:3030/healthz                   # -> {"ok":true}
```

Danach läuft die App unter `http://<server>:3030`. Das Image `ghcr.io/qu3ntyn83/brickwart:latest` baut GitHub Actions
bei jedem Push auf `main`, nachdem die Tests durchgelaufen sind. Wer lieber selbst baut, kommentiert in
`docker-compose.yml` die Zeile `build: .` ein.

Beim ersten Start lädt die App den Katalog (rund 16 MB, etwa eine Minute). Stand und manueller
Start stehen unter **Verwaltung**. Drei Sammlungen sind vorbelegt (Home/Verkauf, Konvolut, Sammlung) und lassen sich
dort umbenennen, löschen und ergänzen.

**Ohne `APP_PASSWORD` kann jeder, der die Adresse erreicht, alles ändern.** Für den Betrieb im Heimnetz ohne Passwort ist
das gedacht, für alles andere nicht (siehe „Von außen erreichbar“).

### 2. Daten aus BrickTracker übernehmen (optional)

Wer von [BrickTracker](https://bricktracker.baerentsen.space/) kommt, kann bis zu drei Instanzen
in die drei vorbelegten Sammlungen einlesen. Erst konsistente Kopien der Datenbanken ziehen, dann importieren
(Pfade anpassen; jede der drei Angaben ist optional):

```bash
mkdir -p ~/bt-export
sudo sqlite3 /pfad/zu/bricktracker/data/app.db ".backup '$HOME/bt-export/Home.db'"
sudo chmod a+r ~/bt-export/*.db

cd /opt/brickwart
sudo docker compose run --rm -v ~/bt-export:/import:ro brickwart \
  python -m app.importer --home /import/Home.db --konvolut /import/Konvolut.db --sammlung /import/Collection.db
```

Der Import liest nur, ruft Rebrickable nicht auf und gibt je Sammlung einen Abgleich aus
(importiert gegen Quelle). Er lässt sich wiederholen: Sets mit bekannter BrickTracker-ID werden
übersprungen. Der Bericht steht danach auch unter **Verwaltung**.

Was der Import umsetzt:

Alte Klick-Status und sprechende Tags werden ohne Zutun in Felder umgestellt: direkt nach dem Import und bei jedem
Start der App, solange noch welche da sind. Davor entsteht die Sicherung `data/backups/brickwart-<Datum>-vor-umstellung.db.gz`.
Was umgestellt wurde und welche Widersprüche es gab, steht danach unter **Verwaltung → Felder je Set**. Schlägt die
Sicherung fehl, passiert nichts und dort erscheint ein Knopf zum Nachholen. Die Umstellung macht daraus:

| BrickTracker | Brickwart |
|---|---|
| Status „Set komplett“ | Set-Status „geprüft“ |
| Status „Set geprüft und gebaut“ | Set-Status „gebaut“ |
| Status oder Tag „# OVP / zum bauen“ | Set-Status „OVP“, Anleitung „vorhanden“ |
| Status „Anleitung vorhanden“, „BA komplett/unbeschädigt“ | Anleitung „vorhanden“ |
| Status „Anleitung beschädigt“ | Anleitung „beschädigt“ |
| Status „BA beschädigt/unvollständig“ | Anleitung „beschädigt & unvollständig“ |
| kein Anleitungs-Status | Anleitung „nicht vorhanden“ |
| Tags „Anleitung #NN“, „N Anleitungen“, „#N“, „BEHALTEN!“ | Anleitungs-Ordner, Anleitungshefte, Exemplar, Behalten |
| Status „Minifiguren komplett“ | alle Figuren des Sets sind bestätigt |
| übrige Tags und unbekannte Status | Tags |
| Fehl-/Defektmengen je Teil, Wunschliste | unverändert |

Bilder werden nicht kopiert. Die App holt sie beim ersten Anzeigen vom Rebrickable-CDN und
legt sie unter `data/img` ab.

### 3. Von außen erreichbar

Einen Reverse Proxy mit HTTPS davorsetzen (Beispiel für Caddy in `Caddyfile.snippet`), `APP_PASSWORD` setzen und
`COOKIE_SECURE=1` eintragen. Die App vertraut den Proxy-Kopfzeilen und sollte deshalb nicht direkt, sondern nur über den Proxy erreichbar sein.

Mit Passwort gilt: **Ansehen darf jeder, ändern nur nach Anmeldung.** Gäste sehen Sets, Minifiguren,
Fehlteile, Statistik und Wunschliste, aber keine Knöpfe zum Ändern, keine Kaufpreise, Notizen und
Lagerorte, keinen Verlauf und keine Verwaltung. Von den Feldern sehen sie nur die, bei denen
„Für Gäste sichtbar“ angehakt ist (anfangs Set-Status und Anleitung). Soll auch das Ansehen ein Passwort brauchen:
`GUESTS_READ=0`. Ohne Passwort kann jeder mit der Adresse die Sammlung ändern.

## Sicherung

Die App sichert den Bestand jede Nacht selbst nach `data/backups/brickwart-JJJJ-MM-TT.db.gz` und behält
die letzten 30 Tage (`BACKUP_KEEP`). Die Kopie ist auch im laufenden Betrieb konsistent. Für ein externes
Backup (z. B. Backrest) genügt der Ordner `data/backups`. Unter **Verwaltung** lässt sich eine Sicherung
sofort anlegen und herunterladen.

Wiederherstellen:

```bash
cd /opt/brickwart && sudo docker compose down
gunzip -c data/backups/brickwart-2026-12-06.db.gz | sudo tee data/brickwart.db > /dev/null
sudo rm -f data/brickwart.db-wal data/brickwart.db-shm && sudo chown 1000:1000 data/brickwart.db
sudo docker compose up -d
```

`data/katalog.db`, `data/catalog/` und `data/img/` sind Cache und bauen sich von selbst neu auf.
`data/uploads/` enthält hochgeladene Bilder von Fremdsets und gehört mit ins Backup.

## Aktualisieren

```bash
cd /opt/brickwart && sudo git pull && sudo docker compose pull && sudo docker compose up -d
```

### Umstieg von BrickVault

Das Projekt hieß früher BrickVault. Wer es unter dem alten Namen betreibt, stellt einmalig um:

```bash
cd /opt/brickvault && sudo docker compose down
sudo git fetch origin && sudo git reset --hard origin/main
sudo docker compose pull && sudo docker compose up -d
```

`.env` und `data/` bleiben unberührt. Beim ersten Start benennt die App `data/brickvault.db` in `data/brickwart.db` um;
ältere Sicherungen unter dem alten Namen bleiben in der Verwaltung sichtbar und zählen bei der Aufbewahrung mit.
Das Image heißt jetzt `ghcr.io/qu3ntyn83/brickwart`, der Container `brickwart`. Der Ordner auf dem Server darf seinen Namen behalten.

## Entwicklung

```bash
pip install -r requirements-dev.txt
pytest -q                                   # läuft ohne Netz gegen eine Mini-Datenbank
DATA_DIR=./data uvicorn app.main:app --reload
```

## Händlerpreise für die Wunschliste

Brickwart fragt für jedes LEGO-Set der Wunschliste die Händlerangebote beim Preisvergleich [Brickfact](https://brickfact.com/de-de) ab
(öffentlicher MCP-Server `https://mcp.brickfact.com/mcp`, kein Schlüssel nötig) und zeigt die zwei günstigsten.

- Nur Neuware von den Händlern, die Brickfact beobachtet; das ist nicht der ganze Markt.
- Sortiert wird nach Gesamtpreis. Fehlt der Versandpreis, zählt der Artikelpreis und das Angebot trägt „zzgl. Versand“.
- Der Link öffnet die Vergleichsseite des Sets bei Brickfact; Direktlinks zum Händler liefert die Quelle nicht. Der Lagerbestand ist ungeprüft.
- Jedes Set wird höchstens einmal am Tag gefragt, mit zwei Sekunden Pause. Bremst der Dienst (HTTP 429), endet der Lauf und der letzte Stand bleibt stehen.
- Bei einer neuen Installation ist der Abruf aus. Ein- und ausschalten unter **Verwaltung → Händlerpreise für die Wunschliste**; dort prüft „Verbindung testen“, ob der Dienst noch antwortet.
- Gäste sehen die Preise nicht.
- Die Nutzungsbedingungen von Brickfact für Website und Apps untersagen automatisiertes Auslesen ohne Zustimmung; der MCP-Server wird dort nicht genannt.
  Wer sichergehen will, fragt bei Brickfact nach. Der Zugang kann jederzeit begrenzt oder beendet werden.

Stellschrauben in der `.env`: `OFFER_AUTO=0` (kein automatischer Abruf), `OFFER_MARKET` (Standard `DE`), `OFFER_REFRESH_HOURS` (Standard 20), `OFFER_PAUSE_SECONDS` (Standard 2).

## Datenquellen

| Quelle | Wofür | Abruf |
|---|---|---|
| [Rebrickable](https://rebrickable.com/downloads/) | Katalog: Sets, Teile, Minifiguren, Farben; Bilder vom CDN | öffentliche CSV-Downloads, wöchentlich; keine API, kein Schlüssel |
| [BrickLink](https://www.bricklink.com/v3/api.page) | Marktwerte (Durchschnitt der Verkäufe) | optional, mit eigenen API-Zugangsdaten in der `.env` |
| [Brickfact](https://brickfact.com/de-de) | Händlerpreise für die Wunschliste | optional, einzuschalten in der Verwaltung |
| Community-Liste (Google Sheet) | voraussichtliche EOL-Daten | optional (`RETIRED_URL`), Prognosen ohne Gewähr |
| lego.com | Link zur Bauanleitung | nur Verweis, kein Abruf |

Für die Nutzung dieser Dienste gelten deren Bedingungen. Brickwart speichert die Daten nur lokal.

## Sicherheit

Hinweise zu Schwachstellen bitte nicht als öffentliches Issue, sondern wie in [SECURITY.md](SECURITY.md) beschrieben.

## Lizenz

[MIT](LICENSE). Schrift: Archivo (SIL Open Font License, `app/static/fonts/OFL.txt`).

LEGO® ist eine Marke der LEGO Gruppe, die dieses Projekt nicht sponsert, autorisiert oder unterstützt.
Brickwart steht in keiner Verbindung zu Rebrickable, BrickLink, Brickfact oder BrickTracker.
