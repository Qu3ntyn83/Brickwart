"""Verlauf mit Rückgängig: jede Änderung merkt sich den Zustand davor."""
import datetime as dt
import json

KEEP = 500
SET_FIELDS = ("confirmed", "collection_id", "description", "storage", "purchase_date", "purchase_location", "purchase_price")


def _now():
    return dt.datetime.now().isoformat(timespec="seconds")


def set_label(c, oid):
    r = c.execute("SELECT m.number, m.name FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num WHERE o.id = %s", (oid,)).fetchone()
    return f"{r['number']} {r['name']}" if r else ""


def log(c, oid, text, undo, label=None):
    cur = c.execute("INSERT INTO changes (at, owned_set_id, label, text, undo) VALUES (%s,%s,%s,%s,%s)",
                    (_now(), oid, label if label is not None else set_label(c, oid), text, json.dumps(undo, ensure_ascii=False)))
    c.execute("DELETE FROM changes WHERE id <= (SELECT max(id) FROM changes) - %s", (KEEP,))
    return cur.lastrowid


def log_part(c, part, text):
    """Teil-Änderung merken. Mehrere Klicks am selben Teil kurz hintereinander zählen als eine Änderung."""
    last = c.execute("SELECT id, at, undo FROM changes WHERE owned_set_id = %s ORDER BY id DESC LIMIT 1", (part["owned_set_id"],)).fetchone()
    if last:
        u = json.loads(last["undo"])
        frisch = (dt.datetime.now() - dt.datetime.fromisoformat(last["at"])).total_seconds() < 90
        if u.get("t") == "part" and u.get("id") == part["id"] and frisch:
            c.execute("UPDATE changes SET text = %s, at = %s WHERE id = %s", (text, _now(), last["id"]))
            return last["id"]
    return log(c, part["owned_set_id"], text,
               {"t": "part", "id": part["id"], "missing": part["missing"], "damaged": part["damaged"], "checked": part["checked"]})


def snapshot(c, oid):
    """Alles, was zu einem Set gehört – für Löschen und Inventar-Neuladen."""
    return {
        "set": c.execute("SELECT * FROM owned_sets WHERE id = %s", (oid,)).fetchone(),
        "figs": c.execute("SELECT fig_num, quantity, confirmed FROM owned_minifigs WHERE owned_set_id = %s", (oid,)).fetchall(),
        "parts": [list(r.values()) for r in c.execute(
            "SELECT fig_num, part_num, color_id, spare, quantity, element, missing, damaged, checked FROM owned_parts WHERE owned_set_id = %s ORDER BY id", (oid,))],
        "statuses": [r["status_id"] for r in c.execute("SELECT status_id FROM set_statuses WHERE owned_set_id = %s", (oid,))],
        "tags": [r["tag_id"] for r in c.execute("SELECT tag_id FROM set_tags WHERE owned_set_id = %s", (oid,))],
        "felder": c.execute("SELECT field_id, option_id, num, text FROM field_values WHERE owned_set_id = %s", (oid,)).fetchall(),
    }


def _restore_inventory(c, oid, snap):
    c.execute("DELETE FROM owned_parts WHERE owned_set_id = %s", (oid,))
    c.execute("DELETE FROM owned_minifigs WHERE owned_set_id = %s", (oid,))
    c.executemany("INSERT INTO owned_minifigs (owned_set_id, fig_num, quantity, confirmed) VALUES (%s,%s,%s,%s)",
                  [(oid, f["fig_num"], f["quantity"], f["confirmed"]) for f in snap["figs"]])
    c.executemany("INSERT INTO owned_parts (owned_set_id, fig_num, part_num, color_id, spare, quantity, element, missing, damaged, checked) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", [(oid, *p) for p in snap["parts"]])


def undo(c, change_id):
    """Änderung zurücknehmen. Gibt (Meldung, owned_set_id oder None) zurück; ValueError, wenn es nicht mehr geht."""
    ch = c.execute("SELECT * FROM changes WHERE id = %s", (change_id,)).fetchone()
    if not ch:
        raise ValueError("Diese Änderung gibt es nicht mehr.")
    u, oid = json.loads(ch["undo"]), ch["owned_set_id"]
    t = u["t"]
    exists = lambda i: c.execute("SELECT 1 FROM owned_sets WHERE id = %s", (i,)).fetchone() is not None
    if t not in ("delete", "move", "felder") and not exists(oid):
        raise ValueError("Das Set gibt es nicht mehr.")
    if t == "part":
        c.execute("UPDATE owned_parts SET missing = %s, damaged = %s, checked = %s WHERE id = %s", (u["missing"], u["damaged"], u["checked"], u["id"]))
    elif t == "fig":
        c.execute("UPDATE owned_minifigs SET confirmed = %s WHERE id = %s", (u["confirmed"], u["fid"]))
        c.executemany("UPDATE owned_parts SET missing = %s WHERE id = %s", [(m, int(pid)) for pid, m in u["parts"].items()])
    elif t == "set":
        fields = {k: v for k, v in u["fields"].items() if k in SET_FIELDS}
        if "collection_id" in fields and not c.execute("SELECT 1 FROM collections WHERE id = %s", (fields["collection_id"],)).fetchone():
            raise ValueError("Die frühere Sammlung gibt es nicht mehr.")
        c.execute(f"UPDATE owned_sets SET {', '.join(k + ' = %s' for k in fields)} WHERE id = %s", (*fields.values(), oid))
    elif t == "label":
        table, col = ("set_statuses", "status_id") if u["art"] == "status" else ("set_tags", "tag_id")
        if u["an"]:
            c.execute(f"INSERT OR IGNORE INTO {table} (owned_set_id, {col}) SELECT %s, id FROM {'statuses' if u['art'] == 'status' else 'tags'} WHERE id = %s", (oid, u["lid"]))
        else:
            c.execute(f"DELETE FROM {table} WHERE owned_set_id = %s AND {col} = %s", (oid, u["lid"]))
    elif t == "move":
        for sid, coll in u["sets"].items():
            c.execute("UPDATE owned_sets SET collection_id = %s WHERE id = %s AND EXISTS (SELECT 1 FROM collections WHERE id = %s)", (coll, sid, coll))
    elif t == "delete":
        s = u["snap"]["set"]
        if exists(s["id"]):
            raise ValueError("Das Set ist schon wieder da.")
        m = u["meta"]
        c.execute("INSERT OR IGNORE INTO sets_meta (set_num, number, name, year, theme_id, theme_name, num_parts, image, url, brand, is_custom) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", tuple(m[k] for k in ("set_num", "number", "name", "year", "theme_id", "theme_name", "num_parts", "image", "url", "brand", "is_custom")))
        coll = c.execute("SELECT id FROM collections WHERE id = %s", (s["collection_id"],)).fetchone() or c.execute("SELECT id FROM collections ORDER BY sort, id LIMIT 1").fetchone()
        c.execute("INSERT INTO owned_sets (id, set_num, collection_id, confirmed, description, storage, purchase_date, purchase_location, purchase_price, source, created_at) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (s["id"], s["set_num"], coll["id"], s["confirmed"], s["description"], s["storage"], s["purchase_date"], s["purchase_location"], s["purchase_price"], s["source"], s["created_at"]))
        for f in u["snap"]["figs"]:
            c.execute("INSERT OR IGNORE INTO figs_meta (fig_num, name) VALUES (%s,%s)", (f["fig_num"], f["fig_num"]))
        _restore_inventory(c, s["id"], u["snap"])
        c.execute("INSERT OR IGNORE INTO set_statuses (owned_set_id, status_id) SELECT %s, id FROM statuses WHERE id IN (SELECT value FROM json_each(%s))", (s["id"], json.dumps(u["snap"]["statuses"])))
        c.execute("INSERT OR IGNORE INTO set_tags (owned_set_id, tag_id) SELECT %s, id FROM tags WHERE id IN (SELECT value FROM json_each(%s))", (s["id"], json.dumps(u["snap"]["tags"])))
        for v in u["snap"].get("felder", []):
            c.execute("INSERT OR IGNORE INTO field_values (owned_set_id, field_id, option_id, num, text) SELECT %s, f.id, %s, %s, %s FROM fields f WHERE f.id = %s "
                      "AND (%s IS NULL OR EXISTS (SELECT 1 FROM field_options o WHERE o.id = %s))",
                      (s["id"], v["option_id"], v["num"], v["text"], v["field_id"], v["option_id"], v["option_id"]))
        oid = s["id"]
    elif t == "feld":
        from . import felder
        felder.stelle_her(c, oid, u["fid"], u["alt"])
    elif t == "felder":
        from . import felder
        for sid, roh in u["sets"].items():
            if exists(sid):
                felder.stelle_her(c, sid, u["fid"], roh)
    elif t == "inventory":
        _restore_inventory(c, oid, u["snap"])
    else:
        raise ValueError("Unbekannte Änderung.")
    c.execute("DELETE FROM changes WHERE id = %s", (change_id,))
    return f"Rückgängig gemacht: {ch['text']}", (oid if exists(oid) else None)
