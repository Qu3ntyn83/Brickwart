"""Frei definierbare Felder je Set.

Zwei Felder haben eine eingebaute Bedeutung (Spalte fields.system):
- set_status: Werte mit "gilt als geprüft" bestätigen das Set; ohne Fehlteile zeigt es dann "komplett".
- exemplar:   laufende Nummer, wenn ein Set mehrfach vorhanden ist (#1, #2 …), automatisch vergeben, änderbar.
"""
import json
import re

TYPEN = {"auswahl": "Auswahl", "zahl": "Zahl", "text": "Text", "haken": "Häkchen"}
FARBEN = {"": "neutral", "gut": "grün", "warn": "gelb"}

# (Name, Typ, für Gäste, Spalte, system, Werte[(Name, Farbe, gilt als geprüft, Standard)])
START = [
    ("Set-Status", "auswahl", 1, 1, "set_status", [("OVP", "", 1, 0), ("ungeprüft", "", 0, 1), ("geprüft", "gut", 1, 0), ("gebaut", "gut", 1, 0)]),
    ("Anleitung", "auswahl", 1, 1, None, [("nicht vorhanden", "", 0, 0), ("vorhanden", "gut", 0, 0), ("unvollständig", "warn", 0, 0),
                                          ("beschädigt", "warn", 0, 0), ("beschädigt & unvollständig", "warn", 0, 0)]),
    ("Anleitungshefte", "zahl", 0, 0, None, []),
    ("Anleitungs-Ordner", "zahl", 0, 1, None, []),
    ("Exemplar", "zahl", 0, 0, "exemplar", []),
    ("Behalten", "haken", 0, 0, None, []),
]


def seed(c):
    """Startfelder anlegen, wenn es noch gar keine Felder gibt."""
    if c.execute("SELECT 1 FROM fields LIMIT 1").fetchone():
        return
    for i, (name, typ, guest, in_table, system, opts) in enumerate(START, 1):
        fid = c.execute("INSERT INTO fields (name, type, guest, in_table, sort, system) VALUES (%s,%s,%s,%s,%s,%s)", (name, typ, guest, in_table, i, system)).lastrowid
        c.executemany("INSERT INTO field_options (field_id, name, color, sort, confirms, standard) VALUES (%s,%s,%s,%s,%s,%s)",
                      [(fid, n, col, j, conf, std) for j, (n, col, conf, std) in enumerate(opts, 1)])


def alle(c, gast=False):
    """Felder in Reihenfolge, jeweils mit ihren Werten (optionen)."""
    fs = c.execute("SELECT * FROM fields " + ("WHERE guest = 1 " if gast else "") + "ORDER BY sort, id").fetchall()
    opts = {}
    for o in c.execute("SELECT * FROM field_options ORDER BY sort, id"):
        opts.setdefault(o["field_id"], []).append(o)
    for f in fs:
        f["optionen"] = opts.get(f["id"], [])
    return fs


def system(c, rolle):
    return c.execute("SELECT * FROM fields WHERE system = %s", (rolle,)).fetchone()


def werte(c, ids):
    """{owned_set_id: {field_id: {option_id, num, text, name, color}}} für die angegebenen Sets."""
    out = {}
    for r in c.execute("SELECT v.*, o.name, o.color FROM field_values v LEFT JOIN field_options o ON o.id = v.option_id "
                       "WHERE v.owned_set_id IN (SELECT value FROM json_each(%s))", (json.dumps(list(ids)),)):
        out.setdefault(r["owned_set_id"], {})[r["field_id"]] = r
    return out


def anzeige(f, v):
    """Wert eines Felds als Text ('' wenn leer)."""
    if not v:
        return ""
    if f["type"] == "auswahl":
        return v["name"] or ""
    if f["type"] == "zahl":
        if v["num"] is None:
            return ""
        n = int(v["num"]) if float(v["num"]).is_integer() else v["num"]
        return f"#{n}" if f["system"] == "exemplar" else str(n).replace(".", ",")
    if f["type"] == "haken":
        return "ja" if v["num"] else ""
    return v["text"] or ""


def _roh(c, oid, fid):
    r = c.execute("SELECT option_id, num, text FROM field_values WHERE owned_set_id = %s AND field_id = %s", (oid, fid)).fetchone()
    return r if r else None


def _parse(c, f, wert):
    """Formularwert -> (option_id, num, text) oder None für leer. ValueError bei ungültiger Eingabe."""
    wert = "" if wert is None else str(wert).strip()
    if wert == "" or (f["type"] == "haken" and wert in ("0", "false", "off")):
        return None
    if f["type"] == "auswahl":
        if not wert.isdigit() or not c.execute("SELECT 1 FROM field_options WHERE id = %s AND field_id = %s", (int(wert), f["id"])).fetchone():
            raise ValueError(f"„{f['name']}“: unbekannter Wert")
        return (int(wert), None, None)
    if f["type"] == "zahl":
        try:
            return (None, float(wert.lstrip("#").replace(",", ".")), None)
        except ValueError:
            raise ValueError(f"„{f['name']}“ braucht eine Zahl")
    if f["type"] == "haken":
        return (None, 1, None)
    return (None, None, wert[:500])


def _schreibe(c, oid, f, neu):
    if neu is None:
        c.execute("DELETE FROM field_values WHERE owned_set_id = %s AND field_id = %s", (oid, f["id"]))
    else:
        c.execute("INSERT INTO field_values (owned_set_id, field_id, option_id, num, text) VALUES (%s,%s,%s,%s,%s) "
                  "ON CONFLICT (owned_set_id, field_id) DO UPDATE SET option_id = excluded.option_id, num = excluded.num, text = excluded.text", (oid, f["id"], *neu))
    if f["system"] == "set_status":
        sync_confirmed(c, oid)


def setze(c, oid, f, wert):
    """Feldwert setzen. Gibt (vorher, nachher) als Rohwerte zurück; beide None-fähig. Schreibt nichts in den Verlauf."""
    alt = _roh(c, oid, f["id"])
    neu = _parse(c, f, wert)
    neu_d = None if neu is None else {"option_id": neu[0], "num": neu[1], "text": neu[2]}
    if alt != neu_d:
        _schreibe(c, oid, f, neu)
    return alt, neu_d


def stelle_her(c, oid, fid, roh):
    """Rohwert aus dem Verlauf zurückschreiben (für Rückgängig)."""
    f = c.execute("SELECT * FROM fields WHERE id = %s", (fid,)).fetchone()
    if not f:
        raise ValueError("Das Feld gibt es nicht mehr.")
    if roh and roh.get("option_id") and not c.execute("SELECT 1 FROM field_options WHERE id = %s", (roh["option_id"],)).fetchone():
        raise ValueError("Der frühere Wert wurde gelöscht.")
    _schreibe(c, oid, f, None if not roh else (roh.get("option_id"), roh.get("num"), roh.get("text")))


def sync_confirmed(c, oid=None):
    """owned_sets.confirmed aus dem Set-Status ableiten (für ein Set oder alle)."""
    f = system(c, "set_status")
    if not f:
        return
    # Für alle Sets: nur die mit gesetztem Set-Status anfassen. Sets ohne Wert behalten ihre Bestätigung,
    # sonst gingen vor der Umstellung die aus BrickTracker übernommenen "Set komplett" verloren.
    wo, args = ("WHERE id = %s", [oid]) if oid else ("WHERE id IN (SELECT owned_set_id FROM field_values WHERE field_id = %s)", [f["id"]])
    c.execute("UPDATE owned_sets SET confirmed = coalesce((SELECT o.confirms FROM field_values v JOIN field_options o ON o.id = v.option_id "
              f"WHERE v.owned_set_id = owned_sets.id AND v.field_id = %s), 0) {wo}", [f["id"], *args])


def aus_formular(c, oid, form, standard=True):
    """Alle Felder aus einem Formular übernehmen (Namen feld_<id>). Fehlt ein Feld im Formular, greift die Vorbelegung."""
    for f in alle(c):
        key = f"feld_{f['id']}"
        if key in form:
            setze(c, oid, f, form[key])
        elif standard and f["type"] == "auswahl":
            std = next((o for o in f["optionen"] if o["standard"]), None)
            if std:
                setze(c, oid, f, std["id"])


def exemplar_vergeben(c, set_num):
    """Ist ein Set mehrfach vorhanden, bekommt jedes Exemplar ohne Nummer die nächste freie (über alle Sammlungen)."""
    f = system(c, "exemplar")
    if not f:
        return 0
    rows = c.execute("SELECT o.id, v.num FROM owned_sets o JOIN collections col ON col.id = o.collection_id "
                     "LEFT JOIN field_values v ON v.owned_set_id = o.id AND v.field_id = %s WHERE o.set_num = %s ORDER BY col.sort, o.created_at, o.id", (f["id"], set_num)).fetchall()
    if len(rows) < 2:
        return 0
    belegt = {int(r["num"]) for r in rows if r["num"] is not None}
    n, vergeben = 1, 0
    for r in rows:
        if r["num"] is None:
            while n in belegt:
                n += 1
            _schreibe(c, r["id"], f, (None, n, None))
            belegt.add(n)
            vergeben += 1
    return vergeben


# ------------------------------------------------------------------ Umstellung alter Status und Tags
def _feld(c, name):
    return c.execute("SELECT * FROM fields WHERE name = %s", (name,)).fetchone()


def _opt(c, f, name):
    r = c.execute("SELECT id FROM field_options WHERE field_id = %s AND lower(name) = lower(%s)", (f["id"], name)).fetchone()
    return r["id"] if r else None


def umstellung(c, ausfuehren=False):
    """Alte Klick-Status und sprechende Tags in Felder überführen.

    Ohne `ausfuehren` nur die Vorschau: {zeilen: [(Beschreibung, Anzahl)], konflikte: [Text], offen: bool}.
    Mit `ausfuehren` werden die Werte gesetzt und die überführten Status/Tags entfernt; unbekannte Status werden zu Tags.
    """
    fs = {k: _feld(c, n) for k, n in dict(status="Set-Status", anl="Anleitung", hefte="Anleitungshefte", ordner="Anleitungs-Ordner", beh="Behalten").items()}
    fs["status"] = system(c, "set_status") or fs["status"]
    fs["ex"] = system(c, "exemplar")
    sets = c.execute("SELECT o.id, o.set_num, o.confirmed, m.number, m.name FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num").fetchall()
    st, tg = {}, {}
    for r in c.execute("SELECT x.owned_set_id AS id, s.name FROM set_statuses x JOIN statuses s ON s.id = x.status_id"):
        st.setdefault(r["id"], set()).add(r["name"].strip().lower())
    for r in c.execute("SELECT x.owned_set_id AS id, t.name FROM set_tags x JOIN tags t ON t.id = x.tag_id"):
        tg.setdefault(r["id"], set()).add(r["name"].strip())
    hat = {(r["owned_set_id"], r["field_id"]) for r in c.execute("SELECT owned_set_id, field_id FROM field_values")}
    OVP = "# ovp / zum bauen"
    BEKANNT = {OVP, "set geprüft und gebaut", "anleitung vorhanden", "ba komplett/unbeschädigt", "anleitung beschädigt", "ba beschädigt/unvollständig"}
    zaehler, konflikte, plan = {}, [], []          # plan: (oid, feldschlüssel, Wert)

    def zaehle(text):
        zaehler[text] = zaehler.get(text, 0) + 1

    for s in sets:
        a, t, label = st.get(s["id"], set()), tg.get(s["id"], set()), f"{s['number']} {s['name']}"
        tl = {x.lower() for x in t}
        if fs["status"] and (s["id"], fs["status"]["id"]) not in hat:
            if "set geprüft und gebaut" in a:
                w = "gebaut"
            elif OVP in a or OVP in tl:
                w = "OVP"
            elif s["confirmed"]:
                w = "geprüft"
            else:
                w = "ungeprüft"
            if "set geprüft und gebaut" in a and (OVP in a or OVP in tl):
                konflikte.append(f"{label}: zugleich „gebaut“ und „OVP“ – wird „gebaut“")
            plan.append((s["id"], "status", w)); zaehle(f"Set-Status → {w}")
        if fs["anl"] and (s["id"], fs["anl"]["id"]) not in hat:
            gut = bool(a & {"anleitung vorhanden", "ba komplett/unbeschädigt"})
            if "ba beschädigt/unvollständig" in a:
                w = "beschädigt & unvollständig"
            elif "anleitung beschädigt" in a:
                w = "beschädigt"
            elif gut or OVP in a or OVP in tl:
                w = "vorhanden"            # ein ungeöffnetes Set enthält seine Anleitung
            else:
                w = "nicht vorhanden"
            if gut and w.startswith("beschädigt"):
                konflikte.append(f"{label}: zugleich „vorhanden“ und „beschädigt“ – wird „{w}“")
            plan.append((s["id"], "anl", w)); zaehle(f"Anleitung → {w}")
        hefte = sorted(int(m.group(1)) for x in t if (m := re.fullmatch(r"(\d+) Anleitungen", x)))
        if hefte and fs["hefte"] and (s["id"], fs["hefte"]["id"]) not in hat:
            plan.append((s["id"], "hefte", hefte[-1])); zaehle("Anleitungshefte aus Tag „N Anleitungen“")
        ordner = sorted(int(m.group(1)) for x in t if (m := re.fullmatch(r"Anleitung #(\d+)", x)))
        if ordner and fs["ordner"] and (s["id"], fs["ordner"]["id"]) not in hat:
            if len(ordner) > 1:
                konflikte.append(f"{label}: mehrere Ordner-Tags ({', '.join('#%02d' % o for o in ordner)}) – übernommen wird #{ordner[0]:02d}")
            plan.append((s["id"], "ordner", ordner[0])); zaehle("Anleitungs-Ordner aus Tag „Anleitung #NN“")
        ex = sorted(int(m.group(1)) for x in t if (m := re.fullmatch(r"#(\d+)", x)))
        if ex and fs["ex"] and (s["id"], fs["ex"]["id"]) not in hat:
            plan.append((s["id"], "ex", ex[0])); zaehle("Exemplar aus Tag „#N“")
        if "behalten!" in tl and fs["beh"] and (s["id"], fs["beh"]["id"]) not in hat:
            plan.append((s["id"], "beh", 1)); zaehle("Behalten aus Tag „BEHALTEN!“")
    unbekannt = sorted({r["name"] for r in c.execute("SELECT name FROM statuses") if r["name"].strip().lower() not in BEKANNT})
    alt_status = c.execute("SELECT count(*) AS n FROM set_statuses").fetchone()["n"]
    alt_tags = c.execute("SELECT count(*) AS n FROM set_tags x JOIN tags t ON t.id = x.tag_id WHERE t.name GLOB '#[0-9]*' OR t.name GLOB 'Anleitung #[0-9]*' "
                         "OR t.name GLOB '[0-9]* Anleitungen' OR lower(t.name) IN ('behalten!', %s)", (OVP,)).fetchone()["n"]
    vorschau = {"zeilen": sorted(zaehler.items()), "konflikte": konflikte, "unbekannt": unbekannt, "offen": bool(alt_status or alt_tags),
                "alt_status": alt_status, "alt_tags": alt_tags}
    if not ausfuehren:
        return vorschau
    for oid, key, w in plan:
        f = fs[key]
        _schreibe(c, oid, f, (_opt(c, f, w), None, None) if f["type"] == "auswahl" else (None, float(w), None))
    # unbekannte alte Status gehen nicht verloren: sie werden zu Tags
    for name in unbekannt:
        c.execute("INSERT OR IGNORE INTO tags (name) VALUES (%s)", (name,))
        c.execute("INSERT OR IGNORE INTO set_tags (owned_set_id, tag_id) SELECT x.owned_set_id, (SELECT id FROM tags WHERE name = %s) "
                  "FROM set_statuses x JOIN statuses s ON s.id = x.status_id WHERE s.name = %s", (name, name))
    c.execute("DELETE FROM set_statuses")
    c.execute("DELETE FROM statuses")
    c.execute("DELETE FROM tags WHERE name GLOB '#[0-9]*' OR name GLOB 'Anleitung #[0-9]*' OR name GLOB '[0-9]* Anleitungen' OR lower(name) IN ('behalten!', %s)", (OVP,))
    c.execute("DELETE FROM set_tags WHERE tag_id NOT IN (SELECT id FROM tags)")
    sync_confirmed(c)
    nummeriert = sum(exemplar_vergeben(c, r["set_num"]) for r in c.execute("SELECT set_num FROM owned_sets GROUP BY set_num HAVING count(*) > 1").fetchall())
    vorschau["nummeriert"] = nummeriert
    return vorschau


def umstellung_auto():
    """Umstellung ohne Zutun: läuft beim Start und nach dem Import, sobald alte Status oder Tags da sind.

    Sichert vorher unter eigenem Namen (die tägliche Sicherung überschreibt sie nicht). Schlägt die Sicherung fehl,
    passiert nichts und der Knopf in der Verwaltung bleibt. Gibt den Bericht zurück oder None.
    """
    import datetime as dt
    import logging
    from . import backup, db
    log = logging.getLogger("brickvault.felder")
    with db.conn() as c:
        seed(c)
        if not umstellung(c)["offen"]:
            return None
    try:
        datei = backup.run(tag=f"{dt.date.today().isoformat()}-vor-umstellung")
    except Exception:
        log.exception("Umstellung nicht gestartet, weil die Sicherung davor fehlschlug")
        return None
    with db.conn() as c:
        v = umstellung(c, ausfuehren=True)
        bericht = {"zeit": dt.datetime.now().isoformat(timespec="seconds"), "sicherung": datei, "zeilen": [list(z) for z in v["zeilen"]],
                   "konflikte": v["konflikte"], "nummeriert": v.get("nummeriert", 0), "unbekannt": v.get("unbekannt", [])}
        db.set_setting(c, "umstellung_bericht", bericht)
    log.info("Alte Status und Tags in Felder umgestellt: %s Feldwerte", sum(n for _, n in v["zeilen"]))
    return bericht
