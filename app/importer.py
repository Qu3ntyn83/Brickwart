"""Import der BrickTracker-Datenbanken (SQLite) in BrickVault.

Aufruf:
  python -m app.importer --home /import/Home.db --konvolut /import/Konvolut.db --sammlung /import/Collection.db

Liest nur aus den SQLite-Dateien (read-only) und ruft Rebrickable nicht auf.
Wiederholbar: bereits importierte Sets (gleiche BrickTracker-ID) werden übersprungen.
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
from urllib.parse import quote

from . import db, felder

# BrickTracker-Standardstatus, die in BrickVault zu "bestätigt" werden statt zu Etiketten
STATUS_SET_OK = {"set komplett", "set is checked"}
STATUS_FIGS_OK = {"minifiguren komplett", "minifigures are collected"}


def _rows(src, sql, args=()):
    return [dict(r) for r in src.execute(sql, args)]


def _date(v):
    """BrickTracker speichert Kaufdatum als Unix-Zeit (REAL) oder Text."""
    if v in (None, ""):
        return None
    try:
        return dt.datetime.fromtimestamp(float(v), dt.timezone.utc).date()
    except (TypeError, ValueError, OSError):
        try:
            return dt.date.fromisoformat(str(v)[:10])
        except ValueError:
            return None


def import_one(c, path, slug):
    if not os.access(path, os.R_OK):
        raise SystemExit(f"Datei nicht lesbar: {path} (Pfad im Container, Rechte und Mount prüfen)")
    # immutable=1: BrickTracker-Kopien stehen im WAL-Modus; ohne das will SQLite im (nur lesbar
    # eingehängten) Ordner eine -shm-Datei anlegen und scheitert. Die Kopien ändern sich nicht mehr.
    src = sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)
    src.row_factory = sqlite3.Row
    coll = c.execute("SELECT id, name FROM collections WHERE slug = %s", (slug,)).fetchone()
    if not coll:
        raise SystemExit(f"Die Sammlung mit dem Kurznamen „{slug}“ gibt es nicht mehr. Unter Verwaltung neu anlegen (Name frei wählbar, "
                         f"der Kurzname steht dort in der Liste) oder diese Datenbank weglassen.")
    rep = {"sammlung": coll["name"], "datei": path, "quelle": {}, "importiert": {}, "hinweise": []}
    cur = c

    # --- Stammdaten -------------------------------------------------------
    cur.executemany(
        "INSERT INTO sets_meta (set_num, number, name, year, theme_id, num_parts, image, url) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (set_num) DO NOTHING",
        [(r["set"], str(r["number"]), r["name"], r["year"], r["theme_id"], r["number_of_parts"], r["image"], r["url"])
         for r in _rows(src, 'SELECT * FROM rebrickable_sets')])
    cur.executemany(
        "INSERT INTO figs_meta (fig_num, name, image, num_parts) VALUES (%s,%s,%s,%s) ON CONFLICT (fig_num) DO NOTHING",
        [(r["figure"], r["name"], r["image"], r["number_of_parts"]) for r in _rows(src, "SELECT * FROM rebrickable_minifigures")])
    cur.executemany(
        "INSERT INTO parts_meta (part_num, color_id, name, color_name, color_rgb, transparent, image, url, bl_part, bl_color_id, bl_color_name) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (part_num, color_id) DO NOTHING",
        [(r["part"], r["color_id"], r["name"], r["color_name"], r["color_rgb"], bool(r["color_transparent"]), r["image"], r["url"],
          r["bricklink_part_num"], r["bricklink_color_id"], r["bricklink_color_name"]) for r in _rows(src, "SELECT * FROM rebrickable_parts")])

    # --- Status und Tags: dynamische Spalten -> Zuordnungstabellen ---------
    status_names = {r["id"]: r["name"].strip() for r in _rows(src, "SELECT id, name FROM bricktracker_metadata_statuses")}
    tag_names = {r["id"]: r["name"].strip() for r in _rows(src, "SELECT id, name FROM bricktracker_metadata_tags")}
    set_ok, figs_ok, labels = set(), set(), {}          # labels: owned_id -> [status name]
    for r in _rows(src, "SELECT * FROM bricktracker_set_statuses"):
        for col, val in r.items():
            if col == "id" or not val:
                continue
            name = status_names.get(col.removeprefix("status_"))
            if name is None:
                rep["hinweise"].append(f"Status-Spalte {col} ohne Namen, übersprungen")
            elif name.lower() in STATUS_SET_OK:
                set_ok.add(r["id"])
            elif name.lower() in STATUS_FIGS_OK:
                figs_ok.add(r["id"])
            else:
                labels.setdefault(r["id"], []).append(name)
    tags = {}
    for r in _rows(src, "SELECT * FROM bricktracker_set_tags"):
        for col, val in r.items():
            if col != "id" and val:
                name = tag_names.get(col.removeprefix("tag_"))
                if name:
                    tags.setdefault(r["id"], set()).add(name)

    def ids_for(table, names):
        out = {}
        for n in sorted(set(names)):
            cur.execute(f"INSERT OR IGNORE INTO {table} (name) VALUES (%s)", (n,))
            out[n] = cur.execute(f"SELECT id FROM {table} WHERE name = %s", (n,)).fetchone()["id"]
        return out
    status_ids = ids_for("statuses", [n for v in labels.values() for n in v])
    tag_ids = ids_for("tags", [n for v in tags.values() for n in v])

    # --- Sets ---------------------------------------------------------------
    sets = _rows(src, "SELECT * FROM bricktracker_sets")
    existing = {r["id"] for r in cur.execute("SELECT id FROM owned_sets").fetchall()}
    new = [s for s in sets if s["id"] not in existing]
    new_ids = {s["id"] for s in new}
    rep["quelle"]["sets"] = len(sets)
    rep["importiert"]["sets"] = len(new)
    if len(new) < len(sets):
        rep["hinweise"].append(f"{len(sets) - len(new)} Sets waren schon importiert und wurden übersprungen")

    def price(v):
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None
    cur.executemany(
        "INSERT INTO owned_sets (id, set_num, collection_id, confirmed, description, storage, purchase_date, purchase_location, purchase_price, source) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        [(s["id"], s["set"], coll["id"], s["id"] in set_ok, s["description"] or None, s["storage"],
          (lambda d: d.isoformat() if d else None)(_date(s["purchase_date"])),
          s["purchase_location"], price(s["purchase_price"]), f"BrickTracker {coll['name']}") for s in new])
    cur.executemany("INSERT INTO set_statuses (owned_set_id, status_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                    [(i, status_ids[n]) for i, v in labels.items() if i in new_ids for n in v])
    cur.executemany("INSERT INTO set_tags (owned_set_id, tag_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                    [(i, tag_ids[n]) for i, v in tags.items() if i in new_ids for n in v])
    rep["importiert"]["status_zuordnungen"] = sum(len(v) for i, v in labels.items() if i in new_ids)
    rep["importiert"]["tag_zuordnungen"] = sum(len(v) for i, v in tags.items() if i in new_ids)

    # --- Minifiguren ----------------------------------------------------------
    figs = [f for f in _rows(src, "SELECT id, figure, sum(quantity) AS quantity FROM bricktracker_minifigures GROUP BY id, figure") if f["id"] in new_ids]
    have = {(f["id"], f["figure"]) for f in figs}
    # Figurenteile ohne Figureneintrag: Figur mit Menge 1 nachtragen, damit nichts verloren geht
    orphans = [o for o in _rows(src, "SELECT DISTINCT id, figure FROM bricktracker_parts WHERE figure IS NOT NULL")
               if o["id"] in new_ids and (o["id"], o["figure"]) not in have]
    for o in orphans:
        cur.execute("INSERT INTO figs_meta (fig_num, name) VALUES (%s,%s) ON CONFLICT DO NOTHING", (o["figure"], o["figure"]))
        figs.append({"id": o["id"], "figure": o["figure"], "quantity": 1})
    if orphans:
        rep["hinweise"].append(f"{len(orphans)} Figuren hatten Teile, aber keinen Figureneintrag – mit Menge 1 nachgetragen")
    rep["quelle"]["minifiguren"] = src.execute("SELECT count(*) FROM bricktracker_minifigures").fetchone()[0]
    rep["importiert"]["minifiguren"] = len(figs) - len(orphans)
    cur.executemany("INSERT INTO owned_minifigs (owned_set_id, fig_num, quantity, confirmed) VALUES (%s,%s,%s,%s)",
                    [(f["id"], f["figure"], f["quantity"], f["id"] in figs_ok) for f in figs])

    # --- Teile (komplettes Inventar inkl. Fehl-/Schadensmengen) ---------------
    n = miss = dmg = 0

    def part_rows():
        nonlocal n, miss, dmg
        for r in src.execute("SELECT id, figure, part, color, spare, quantity, element, missing, damaged, checked FROM bricktracker_parts"):
            if r["id"] not in new_ids:
                continue
            n += 1
            miss += r["missing"] or 0
            dmg += r["damaged"] or 0
            yield (r["id"], r["figure"], r["part"], r["color"], bool(r["spare"]), r["quantity"],
                   None if r["element"] is None else str(r["element"]), r["missing"] or 0, r["damaged"] or 0, bool(r["checked"]))
    cur.executemany("INSERT INTO owned_parts (owned_set_id, fig_num, part_num, color_id, spare, quantity, element, missing, damaged, checked) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", part_rows())
    rep["quelle"]["teilezeilen"] = src.execute("SELECT count(*) FROM bricktracker_parts").fetchone()[0]
    rep["quelle"]["fehlteile"] = src.execute("SELECT coalesce(sum(missing),0) FROM bricktracker_parts").fetchone()[0]
    rep["quelle"]["beschaedigt"] = src.execute("SELECT coalesce(sum(damaged),0) FROM bricktracker_parts").fetchone()[0]
    rep["importiert"].update(teilezeilen=n, fehlteile=miss, beschaedigt=dmg)

    # --- Wunschliste ------------------------------------------------------------
    wishes = _rows(src, "SELECT * FROM bricktracker_wishes")
    for w in wishes:
        cur.execute("INSERT INTO sets_meta (set_num, number, name, year, theme_id, num_parts, image, url) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (set_num) DO NOTHING",
                    (w["set"], w["set"].rsplit("-", 1)[0], w["name"], w["year"], w["theme_id"], w["number_of_parts"], w["image"], w["url"]))
        cur.execute("INSERT INTO wishes (set_num, collection_id) VALUES (%s,%s) ON CONFLICT (set_num) DO NOTHING", (w["set"], coll["id"]))
    rep["quelle"]["wuensche"] = rep["importiert"]["wuensche"] = len(wishes)

    # --- Widersprüche: als komplett markiert, aber Teile fehlen -------------------
    conflicts = cur.execute(
        "SELECT o.set_num, m.name, s.missing FROM owned_sets o JOIN v_set_state s ON s.id = o.id JOIN sets_meta m ON m.set_num = o.set_num "
        "WHERE o.confirmed AND s.missing > 0 AND o.id IN (SELECT value FROM json_each(%s)) ORDER BY 1", (db.ids(new_ids),)).fetchall()
    rep["widersprueche"] = [f"{r['set_num']} {r['name']}: als komplett markiert, {r['missing']} Teile fehlen" for r in conflicts]
    src.close()
    return rep


def run(paths: dict):
    db.init_schema()
    with db.conn() as c:
        felder.seed(c)
    reports = []
    with db.conn() as c:
        for slug, path in paths.items():
            if path:
                reports.append(import_one(c, path, slug))
        # Themennamen nachtragen, falls der Katalog schon geladen ist
        c.execute("UPDATE sets_meta SET theme_name = (SELECT t.name FROM cat_themes t WHERE t.id = sets_meta.theme_id) WHERE theme_name IS NULL")
        hist = db.get_setting(c, "import_reports", [])
        hist.append({"zeit": dt.datetime.now().isoformat(timespec="seconds"), "berichte": reports})
        db.set_setting(c, "import_reports", hist[-5:])
    return reports


def main():
    ap = argparse.ArgumentParser(description="BrickTracker-Datenbanken nach BrickVault importieren")
    ap.add_argument("--home"), ap.add_argument("--konvolut"), ap.add_argument("--sammlung")
    a = ap.parse_args()
    if not (a.home or a.konvolut or a.sammlung):
        ap.error("mindestens eine Datenbank angeben")
    reports = run({"home": a.home, "konvolut": a.konvolut, "sammlung": a.sammlung})
    ok = True
    for r in reports:
        print(f"\n== {r['sammlung']}  ({r['datei']})")
        for k, v in r["importiert"].items():
            q = r["quelle"].get(k)
            flag = "" if q is None or q == v else f"   <-- Quelle: {q}"
            ok = ok and (q is None or q == v or bool(r["hinweise"]))
            print(f"  {k:20} {v}{flag}")
        for h in r["hinweise"]:
            print("  Hinweis:", h)
        for w in r["widersprueche"]:
            print("  Widerspruch:", w)
    from . import felder
    b = felder.umstellung_auto()
    if b:
        print(f"\n== Status und Tags in Felder umgestellt (Stand davor: backups/{b['sicherung']})")
        for text, n in b["zeilen"]:
            print(f"  {text:50} {n}")
        for k in b["konflikte"]:
            print("  Widerspruch:", k)
    db.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
