"""Datenbankzugriff: SQLite im Datenordner, kein eigener Datenbankserver.

- data/brickwart.db  Bestand (das ist die Datei, die gesichert werden muss)
- data/katalog.db     Rebrickable-Katalog, jederzeit neu ladbar; als "kat" angehängt,
                      damit das Katalog-Update den Bestand nicht für Schreibzugriffe sperrt
"""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
_init_lock = threading.Lock()


class Conn:
    """Dünne Hülle: %s-Platzhalter, dict-Zeilen, execute() gibt den Cursor zurück."""

    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, args=()):
        return self.raw.execute(sql.replace("%s", "?"), args)

    def executemany(self, sql, rows):
        return self.raw.executemany(sql.replace("%s", "?"), rows)

    def rollback(self):
        self.raw.rollback()


def _dict(cursor, row):
    return {d[0]: v for d, v in zip(cursor.description, row)}


def uebernehmen():
    """Die App hieß früher BrickVault: eine vorhandene brickvault.db wird einmalig in brickwart.db umbenannt.

    Samt -wal und -shm, damit nichts aus dem Schreibprotokoll verloren geht. Passiert vor der ersten Verbindung.
    """
    neu, alt = DATA_DIR / "brickwart.db", DATA_DIR / ("brick" + "vault.db")
    if neu.exists() or not alt.exists():
        return False
    for endung in ("", "-wal", "-shm"):
        a = alt.with_name(alt.name + endung)
        if a.exists():
            a.rename(neu.with_name(neu.name + endung))
    return True


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    uebernehmen()
    raw = sqlite3.connect(DATA_DIR / "brickwart.db", timeout=30)
    raw.row_factory = _dict
    raw.execute("PRAGMA journal_mode = WAL")
    raw.execute("PRAGMA synchronous = NORMAL")
    raw.execute("PRAGMA foreign_keys = ON")
    raw.execute("ATTACH DATABASE ? AS kat", (str(DATA_DIR / "katalog.db"),))
    raw.execute("PRAGMA kat.journal_mode = WAL")
    return raw


@contextmanager
def conn():
    """Verbindung mit Transaktion: Commit am Ende, Rollback bei Fehler."""
    raw = connect()
    try:
        yield Conn(raw)
        raw.commit()
    except BaseException:
        raw.rollback()
        raise
    finally:
        raw.close()


def ids(values):
    """Liste als Parameter für  ... IN (SELECT value FROM json_each(%s))"""
    return json.dumps(list(values))


def init_schema():
    sql = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
    with _init_lock:
        raw = connect()
        try:
            raw.executescript(sql)
            # Nachträglich hinzugekommene Spalten (bestehende Datenbanken bleiben erhalten)
            cols = {r["name"] for r in raw.execute("PRAGMA table_info(wishes)")}
            if "eol_date" not in cols:
                raw.execute("ALTER TABLE wishes ADD COLUMN eol_date text")
            raw.commit()
        finally:
            raw.close()


def get_setting(c, key, default=None):
    row = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(c, key, value):
    c.execute("INSERT INTO settings (key, value) VALUES (%s, %s) "
              "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, json.dumps(value, ensure_ascii=False)))


def close():
    pass
