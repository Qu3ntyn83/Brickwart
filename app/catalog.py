"""Rebrickable-Katalog aus den öffentlichen CSV-Downloads (kein API-Key, keine API-Last).

- refresh(): lädt die Dumps herunter und ersetzt die cat_*-Tabellen (Datei katalog.db) in einer Transaktion.
- add_owned_set(): legt ein Set mit komplettem Inventar (Teile, Minifiguren, Figurenteile) an.
"""
import csv
import datetime as dt
import gzip
import io
import logging
import os
import threading
import uuid
from pathlib import Path

import httpx

from . import db

log = logging.getLogger("brickvault.catalog")
BASE = "https://cdn.rebrickable.com/media/downloads/"
DATA_DIR = db.DATA_DIR
REFRESH_DAYS = int(os.environ.get("CATALOG_REFRESH_DAYS", "7"))
UA = {"User-Agent": "BrickVault (self-hosted collection tracker)"}
# Dieselbe Community-Liste, die BrickTracker für "retired sets" nutzt. Die Daten sind Prognosen, keine LEGO-Angaben.
RETIRED_URL = os.environ.get("RETIRED_URL", "https://docs.google.com/spreadsheets/d/1rlYfEXtNKxUOZt2Mfv0H17DvK7bj6Pe0CuYwq6ay8WA/gviz/tq"
                             "?tqx=out:csv&sheet=Sorted%20by%20Retirement%20Date")

_int = lambda v: int(v) if v not in ("", None) else None
_txt = lambda v: v if v != "" else None
_bool = lambda v: 1 if v in ("True", "t", "true", "1") else 0
# Datei -> (Zieltabelle, [(CSV-Spalte, Umwandlung)])
FILES = {
    "themes": ("cat_themes", [("id", _int), ("name", _txt), ("parent_id", _int)]),
    "colors": ("cat_colors", [("id", _int), ("name", _txt), ("rgb", _txt), ("is_trans", _bool)]),
    "parts": ("cat_parts", [("part_num", _txt), ("name", _txt), ("part_cat_id", _int), ("part_material", _txt)]),
    "sets": ("cat_sets", [("set_num", _txt), ("name", _txt), ("year", _int), ("theme_id", _int), ("num_parts", _int), ("img_url", _txt)]),
    "minifigs": ("cat_minifigs", [("fig_num", _txt), ("name", _txt), ("num_parts", _int), ("img_url", _txt)]),
    "inventories": ("cat_inventories", [("id", _int), ("version", _int), ("set_num", _txt)]),
    "inventory_parts": ("cat_inventory_parts", [("inventory_id", _int), ("part_num", _txt), ("color_id", _int), ("quantity", _int), ("is_spare", _bool), ("img_url", _txt)]),
    "inventory_minifigs": ("cat_inventory_minifigs", [("inventory_id", _int), ("fig_num", _txt), ("quantity", _int)]),
}
_lock = threading.Lock()
state = {"running": False, "error": "", "retired_error": ""}


def download(target: Path):
    target.mkdir(parents=True, exist_ok=True)
    with httpx.Client(headers=UA, timeout=120, follow_redirects=True) as cl:
        for name in FILES:
            tmp = target / f"{name}.csv.gz.tmp"
            with cl.stream("GET", f"{BASE}{name}.csv.gz") as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1 << 16):
                        f.write(chunk)
            tmp.replace(target / f"{name}.csv.gz")


def load(source: Path):
    """Ersetzt alle cat_*-Tabellen aus den .csv.gz in `source` (eine Transaktion auf katalog.db)."""
    counts = {}
    with db.conn() as c:
        for name, (table, cols) in FILES.items():
            with gzip.open(source / f"{name}.csv.gz", "rt", encoding="utf-8", newline="") as f:
                rd = csv.reader(f)
                header = next(rd)
                idx = [(header.index(col), conv) for col, conv in cols]
                c.execute(f"DELETE FROM {table}")
                cur = c.executemany(f"INSERT OR REPLACE INTO {table} VALUES ({','.join('?' * len(cols))})",
                                    (tuple(conv(row[i]) for i, conv in idx) for row in rd if len(row) == len(header)))
                counts[name] = c.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]
    with db.conn() as c:  # kurzer Schreibzugriff auf den Bestand, getrennt vom langen Katalog-Laden
        c.execute("UPDATE sets_meta SET theme_name = (SELECT t.name FROM cat_themes t WHERE t.id = sets_meta.theme_id) "
                  "WHERE is_custom = 0 AND theme_id IN (SELECT id FROM cat_themes)")
        db.set_setting(c, "catalog", {"geladen": dt.datetime.now().isoformat(timespec="seconds"), "zeilen": counts})
        c.execute("PRAGMA kat.optimize")
    return counts


def parse_retired(text):
    """CSV der Auslaufliste -> [(Setnummer, Name, ISO-Datum)]. Zeilen ohne lesbares Datum werden ausgelassen."""
    rd = csv.reader(io.StringIO(text))
    header = [h.strip() for h in next(rd, [])]
    try:
        i_num, i_name, i_date = header.index("Set #"), header.index("Set Name"), header.index("Retirement Date")
    except ValueError:
        raise ValueError(f"Auslaufliste hat ein unbekanntes Format: {header[:8]}")
    out = {}
    for row in rd:
        if len(row) <= max(i_num, i_name, i_date) or not row[i_num].strip():
            continue
        for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%m/%d/%Y"):
            try:
                out[row[i_num].strip()] = (row[i_num].strip(), row[i_name].strip(), dt.datetime.strptime(row[i_date].strip(), fmt).date().isoformat())
                break
            except ValueError:
                pass
    return list(out.values())


def refresh_retired():
    """Auslaufliste laden. Fehler hier lassen den übrigen Katalog unberührt."""
    if not RETIRED_URL:
        return
    try:
        r = httpx.get(RETIRED_URL, headers=UA, timeout=60, follow_redirects=True)
        r.raise_for_status()
        rows = parse_retired(r.text)
        if not rows:
            raise ValueError("Auslaufliste ist leer")
        with db.conn() as c:
            c.execute("DELETE FROM cat_retired")
            c.executemany("INSERT OR REPLACE INTO cat_retired VALUES (?,?,?)", rows)
        with db.conn() as c:
            db.set_setting(c, "retired", {"geladen": dt.datetime.now().isoformat(timespec="seconds"), "zeilen": len(rows)})
        state["retired_error"] = ""
    except Exception as e:
        log.exception("Auslaufliste konnte nicht geladen werden")
        state["retired_error"] = f"{type(e).__name__}: {e}"


def retired_info():
    with db.conn() as c:
        return db.get_setting(c, "retired")


def retired_due():
    i = retired_info()
    return bool(RETIRED_URL) and (not i or dt.datetime.now() - dt.datetime.fromisoformat(i["geladen"]) > dt.timedelta(days=REFRESH_DAYS))


def refresh():
    """Download + Laden. Gibt False zurück, wenn schon ein Lauf aktiv ist."""
    if not _lock.acquire(blocking=False):
        return False
    state.update(running=True, error="")
    try:
        target = DATA_DIR / "catalog"
        download(target)
        load(target)
        log.info("Katalog aktualisiert")
        refresh_retired()
    except Exception as e:  # Fehler anzeigen statt den Hintergrundthread sterben zu lassen
        log.exception("Katalog-Aktualisierung fehlgeschlagen")
        state["error"] = f"{type(e).__name__}: {e}"
    finally:
        state["running"] = False
        _lock.release()
    return True


def info():
    with db.conn() as c:
        return db.get_setting(c, "catalog")


def due():
    i = info()
    if not i:
        return True
    return dt.datetime.now() - dt.datetime.fromisoformat(i["geladen"]) > dt.timedelta(days=REFRESH_DAYS)


def scheduler():
    """Hintergrundthread: lädt den Katalog beim ersten Start und danach alle REFRESH_DAYS Tage."""
    ev = threading.Event()
    while True:
        try:
            if due():
                refresh()
            elif retired_due() and not state["retired_error"]:
                refresh_retired()
        except Exception:
            log.exception("Katalog-Planer")
        ev.wait(3600)


def search(c, q, limit=12):
    q = q.strip()
    if not q:
        return []
    return c.execute(
        "SELECT s.set_num, s.name, s.year, s.num_parts, s.img_url, t.name AS theme FROM cat_sets s LEFT JOIN cat_themes t ON t.id = s.theme_id "
        "WHERE s.set_num LIKE %s OR s.name LIKE %s "
        "ORDER BY (s.set_num = %s OR s.set_num = %s) DESC, (s.set_num LIKE %s) DESC, s.year DESC NULLS LAST LIMIT %s",
        (q + "%", "%" + q + "%", q, q + "-1", q + "%", limit)).fetchall()


def ensure_meta(c, set_num):
    """Stammdaten eines Katalog-Sets nach sets_meta übernehmen. None, wenn unbekannt."""
    row = c.execute("SELECT set_num FROM sets_meta WHERE set_num = %s", (set_num,)).fetchone()
    if row:
        return set_num
    s = c.execute("SELECT s.*, t.name AS theme FROM cat_sets s LEFT JOIN cat_themes t ON t.id = s.theme_id WHERE s.set_num = %s", (set_num,)).fetchone()
    if not s:
        return None
    c.execute("INSERT INTO sets_meta (set_num, number, name, year, theme_id, theme_name, num_parts, image, url) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
              (s["set_num"], s["set_num"].rsplit("-", 1)[0], s["name"], s["year"], s["theme_id"], s["theme"], s["num_parts"], s["img_url"],
               f"https://rebrickable.com/sets/{s['set_num']}/"))
    return set_num


def _latest_inventory(c, set_num):
    r = c.execute("SELECT id FROM cat_inventories WHERE set_num = %s ORDER BY version DESC LIMIT 1", (set_num,)).fetchone()
    return r["id"] if r else None


def _copy_parts(c, owned_id, inventory_id, fig_num=None):
    """Teile eines Katalog-Inventars als Bestand anlegen; Stammdaten ergänzen."""
    # BrickLink-Farb-ID steht nicht in den CSVs: aus bereits bekannten Teilen derselben Farbe übernehmen
    c.execute(
        "INSERT OR IGNORE INTO parts_meta (part_num, color_id, name, color_name, color_rgb, transparent, image, url, bl_color_id, bl_color_name) "
        "SELECT ip.part_num, ip.color_id, p.name, col.name, col.rgb, col.is_trans, max(ip.img_url), "
        "       'https://rebrickable.com/parts/' || ip.part_num || '/', "
        "       (SELECT x.bl_color_id FROM parts_meta x WHERE x.color_id = ip.color_id AND x.bl_color_id IS NOT NULL LIMIT 1), "
        "       (SELECT x.bl_color_name FROM parts_meta x WHERE x.color_id = ip.color_id AND x.bl_color_id IS NOT NULL LIMIT 1) "
        "FROM cat_inventory_parts ip LEFT JOIN cat_parts p ON p.part_num = ip.part_num LEFT JOIN cat_colors col ON col.id = ip.color_id "
        "WHERE ip.inventory_id = %s GROUP BY ip.part_num, ip.color_id", (inventory_id,))
    c.execute(
        "INSERT INTO owned_parts (owned_set_id, fig_num, part_num, color_id, spare, quantity) "
        "SELECT %s, %s, part_num, color_id, is_spare, sum(quantity) FROM cat_inventory_parts WHERE inventory_id = %s GROUP BY part_num, color_id, is_spare",
        (owned_id, fig_num, inventory_id))


def add_owned_set(c, set_num, collection_id, source="manuell", **extra):
    """Besitz-Eintrag mit Inventar aus dem Katalog anlegen. Gibt (id, hinweis) zurück."""
    if not ensure_meta(c, set_num):
        raise ValueError(f"Set {set_num} ist weder im Katalog noch in den Stammdaten")
    oid = str(uuid.uuid4())
    c.execute("INSERT INTO owned_sets (id, set_num, collection_id, source, description, purchase_date, purchase_location, purchase_price) "
              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
              (oid, set_num, collection_id, source, extra.get("description"), extra.get("purchase_date"),
               extra.get("purchase_location"), extra.get("purchase_price")))
    if not fill_inventory(c, oid, set_num):
        return oid, "Kein Inventar im Katalog gefunden – Set ohne Teileliste angelegt."
    return oid, ""


def fill_inventory(c, oid, set_num):
    """Teile, Minifiguren und Figurenteile aus dem Katalog an ein bestehendes Set hängen. False, wenn der Katalog nichts hat."""
    inv = _latest_inventory(c, set_num)
    if inv is None:
        return False
    _copy_parts(c, oid, inv)
    for f in c.execute("SELECT fig_num, sum(quantity) AS quantity FROM cat_inventory_minifigs WHERE inventory_id = %s GROUP BY 1", (inv,)).fetchall():
        c.execute("INSERT OR IGNORE INTO figs_meta (fig_num, name, image, num_parts) SELECT fig_num, name, img_url, num_parts FROM cat_minifigs WHERE fig_num = %s", (f["fig_num"],))
        c.execute("INSERT OR IGNORE INTO figs_meta (fig_num, name) VALUES (%s, %s)", (f["fig_num"], f["fig_num"]))
        c.execute("INSERT INTO owned_minifigs (owned_set_id, fig_num, quantity) VALUES (%s,%s,%s)", (oid, f["fig_num"], f["quantity"]))
        finv = _latest_inventory(c, f["fig_num"])
        if finv is not None:
            _copy_parts(c, oid, finv, f["fig_num"])
    return True
