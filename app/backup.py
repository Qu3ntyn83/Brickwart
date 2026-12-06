"""Tägliche Sicherung der Bestandsdatenbank nach DATA_DIR/backups (konsistent, auch im laufenden Betrieb)."""
import datetime as dt
import gzip
import logging
import os
import shutil
import sqlite3
import threading

from . import db

log = logging.getLogger("brickvault.backup")
DIR = db.DATA_DIR / "backups"
KEEP = int(os.environ.get("BACKUP_KEEP", "30"))
_lock = threading.Lock()
state = {"error": ""}


def run(tag=None):
    """Sicherung anlegen (eine je Tag, eine vorhandene von heute wird ersetzt). Gibt den Dateinamen zurück."""
    with _lock:
        DIR.mkdir(parents=True, exist_ok=True)
        name = f"brickvault-{tag or dt.date.today().isoformat()}.db.gz"
        tmp = DIR / "sicherung.tmp"
        try:
            src = sqlite3.connect(db.DATA_DIR / "brickvault.db", timeout=30)
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)          # SQLite-Backup-API: konsistente Kopie trotz gleichzeitiger Schreibzugriffe
            finally:
                dst.close()
                src.close()
            with open(tmp, "rb") as f, gzip.open(DIR / (name + ".tmp"), "wb", compresslevel=6) as g:
                shutil.copyfileobj(f, g, 1 << 20)
            (DIR / (name + ".tmp")).replace(DIR / name)
            state["error"] = ""
        except Exception as e:
            state["error"] = f"{type(e).__name__}: {e}"
            log.exception("Sicherung fehlgeschlagen")
            raise
        finally:
            tmp.unlink(missing_ok=True)
        for old in sorted(p for p in DIR.glob("brickvault-*.db.gz"))[:-KEEP] if KEEP > 0 else []:
            old.unlink(missing_ok=True)
        return name


def files():
    if not DIR.is_dir():
        return []
    return [{"name": p.name, "datum": p.name[11:21], "mb": p.stat().st_size / 1e6}
            for p in sorted(DIR.glob("brickvault-*.db.gz"), reverse=True)]


def scheduler():
    """Hintergrundthread: sichert, sobald für heute noch keine Sicherung existiert; prüft stündlich."""
    ev = threading.Event()
    while True:
        try:
            if not (DIR / f"brickvault-{dt.date.today().isoformat()}.db.gz").exists():
                run()
        except Exception:
            pass
        ev.wait(3600)
