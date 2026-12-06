# Sicherheit

## Schwachstelle melden

Bitte kein öffentliches Issue. Stattdessen im Repository unter **Security → Report a vulnerability** eine private Meldung
anlegen (GitHub Private Vulnerability Reporting). Hilfreich sind: betroffene Version oder Commit, Schritte zum Nachstellen
und die Auswirkung.

Unterstützt wird der jeweils aktuelle Stand von `main` bzw. das Image `latest`.

## Betrieb

- Ohne `APP_PASSWORD` gibt es keinen Schutz: Jeder, der die Adresse erreicht, kann ändern und die Datenbank herunterladen.
- Von außen nur hinter einem Reverse Proxy mit HTTPS betreiben, `COOKIE_SECURE=1` setzen und den Port der App nicht direkt freigeben.
- Mit Passwort dürfen Gäste standardmäßig lesen (ohne Kaufpreise, Notizen, Lagerorte und Verwaltung). `GUESTS_READ=0` sperrt auch das.
- BrickLink-Zugangsdaten stehen nur in der `.env`, nie in der Datenbank. `.env` und `data/` gehören nicht ins Repository.
- Sicherungen unter `data/backups` enthalten den gesamten Bestand einschließlich Kaufpreisen.
