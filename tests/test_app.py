import gzip
import json
import re
import sqlite3

import httpx
import pytest

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


# ------------------------------------------------------------------ Import
def test_import_zahlen_und_hinweise(env, q):
    r = env["reports"][0]
    assert r["importiert"]["sets"] == r["quelle"]["sets"] == 3
    assert r["importiert"]["teilezeilen"] == r["quelle"]["teilezeilen"] == 9
    assert r["importiert"]["fehlteile"] == 2 and r["importiert"]["beschaedigt"] == 1
    assert r["importiert"]["wuensche"] == 1
    assert any("nachgetragen" in h for h in r["hinweise"])                 # Figurenteil ohne Figureneintrag
    assert any("1000-1" in w for w in r["widersprueche"])                  # B: "Set komplett", aber 2 Teile fehlen
    assert q("SELECT quantity FROM owned_minifigs WHERE owned_set_id = %s", env["B"])[0]["quantity"] == 1


def test_import_status_werden_zu_bestaetigung_und_etiketten(env, q):
    a = q("SELECT confirmed FROM owned_sets WHERE id = %s", env["A"])[0]
    assert a["confirmed"] == 1                                             # "Set komplett" -> bestätigt
    assert q("SELECT confirmed FROM owned_minifigs WHERE owned_set_id = %s", env["A"])[0]["confirmed"] == 1
    assert [r["name"] for r in q("SELECT name FROM statuses")] == ["Anleitung vorhanden"]
    assert {r["name"] for r in q("SELECT t.name FROM set_tags st JOIN tags t ON t.id = st.tag_id WHERE st.owned_set_id = %s", env["C"])} == {"#1", "Kiste A"}
    b = q("SELECT purchase_date, purchase_price, description FROM owned_sets WHERE id = %s", env["B"])[0]
    assert b["purchase_date"] == "2023-11-14" and b["purchase_price"] == 12.5 and b["description"] == "zweites Exemplar"


def test_import_wiederholen_legt_nichts_doppelt_an(env, q):
    from app import importer
    rep = importer.run({"home": None, "konvolut": None, "sammlung": env["import_path"]})[0]
    assert rep["importiert"]["sets"] == 0
    assert q("SELECT count(*) AS n FROM owned_sets WHERE source LIKE 'BrickTracker%'")[0]["n"] == 3


def test_zustand_nach_import(env, q):
    st = {r["id"]: r for r in q("SELECT * FROM v_set_state")}
    assert st[env["A"]]["state"] == "komplett" and st[env["A"]]["damaged"] == 1
    assert st[env["B"]]["state"] == "unvollstaendig" and st[env["B"]]["missing"] == 2
    assert st[env["C"]]["state"] == "offen"


# ------------------------------------------------------------------ Seiten
@pytest.mark.parametrize("ansicht", ["raster", "tabelle"])
@pytest.mark.parametrize("url", ["/", "/?c=sammlung&zustand=unvollstaendig&sort=fehlteile", "/?q=test&thema=Star+Wars&jahr=2020", "/?sort=wert&richtung=auf",
                                 "/sets/neu", "/minifiguren", "/minifiguren?filter=mehrfach&sort=stueck", "/minifiguren?c=album", "/minifiguren/fig-000001",
                                 "/fehlteile", "/fehlteile?quelle=alle&nur=deckbar", "/fehlteile/export.csv", "/fehlteile/bricklink.xml",
                                 "/statistik", "/statistik?c=sammlung", "/statistik?c=home", "/wunschliste", "/wunschliste?sort=teile",
                                 "/verwaltung", "/verlauf", "/healthz", "/api/katalog?q=test"])
def test_seiten_antworten(client, url, ansicht):
    assert client.get(url, cookies={"ansicht": ansicht}).status_code == 200


def test_unbekanntes_set_ist_404(client):
    assert client.get("/sets/00000000-0000-4000-8000-000000000000").status_code == 404
    assert client.get("/sets/kaputt").status_code == 404


def test_bildproxy_nur_fuer_rebrickable(client):
    assert client.get("/img", params={"u": "https://example.com/a.jpg"}).status_code == 400
    assert client.get("/img", params={"u": "http://cdn.rebrickable.com/a.jpg"}).status_code == 400


# ------------------------------------------------------------------ Anlegen aus dem Katalog
def test_set_aus_katalog_nimmt_neueste_inventarversion(neu, q):
    oid = neu()
    teile = q("SELECT fig_num, part_num, color_id, spare, quantity FROM owned_parts WHERE owned_set_id = %s ORDER BY fig_num IS NOT NULL, color_id, spare", oid)
    assert [(t["part_num"], t["color_id"], t["spare"], t["quantity"]) for t in teile if not t["fig_num"]] == [("3001", 0, 0, 4), ("3001", 4, 0, 2), ("3001", 4, 1, 1)]
    assert {t["part_num"] for t in teile if t["fig_num"] == "fig-000001"} == {"3626", "970"}
    assert q("SELECT quantity FROM owned_minifigs WHERE owned_set_id = %s", oid)[0]["quantity"] == 2
    # BrickLink-Farbe wird von bereits bekannten Teilen derselben Farbe übernommen
    assert q("SELECT bl_color_id FROM parts_meta WHERE part_num = '970' AND color_id = 0")[0]["bl_color_id"] in (11, None)


def test_unbekannte_setnummer_fuehrt_zurueck_zum_formular(client):
    r = client.post("/sets/anlegen", data={"art": "lego", "set_num": "99999", "collection_id": 1})
    assert r.status_code == 303 and r.headers["location"] == "/sets/neu"


def test_set_ohne_kataloginventar_wird_trotzdem_angelegt(neu, q, client):
    oid = neu("3000")
    assert q("SELECT count(*) AS n FROM owned_parts WHERE owned_set_id = %s", oid)[0]["n"] == 0
    assert "Ohne Inventar" in client.get("/verwaltung").text                # taucht unter "Sets ohne Teileliste" auf


def test_anleitungslink_und_figurenlink(neu, client):
    t = client.get(f"/sets/{neu()}").text
    assert "lego.com/de-de/service/building-instructions/1000" in t
    assert 'href="/minifiguren/fig-000001"' in t


# ------------------------------------------------------------------ Zustand, Figuren, Rückgängig
def test_teil_fehlt_macht_set_unvollstaendig_und_ersatzteile_zaehlen_nicht(neu, client, q):
    oid = neu()
    p = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND fig_num IS NULL AND spare = 0 AND color_id = 0", oid)[0]["id"]
    r = client.post(f"/api/teile/{p}", json={"missing": 99}).json()
    assert r["missing"] == 4 and r["set"]["state"] == "unvollstaendig"      # auf die Menge begrenzt
    assert client.post(f"/api/teile/{p}", json={"missing": 0}).json()["set"]["state"] == "offen"
    sp = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND spare = 1", oid)[0]["id"]
    assert client.post(f"/api/teile/{sp}", json={"missing": 1}).json()["set"]["state"] == "offen"


def test_figurenteil_fehlt_macht_figur_und_set_unvollstaendig(neu, client, q):
    oid = neu()
    fid = q("SELECT id FROM owned_minifigs WHERE owned_set_id = %s", oid)[0]["id"]
    kopf = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND part_num = '3626'", oid)[0]["id"]
    r = client.post(f"/api/teile/{kopf}", json={"missing": 5}).json()
    assert r["missing"] == 2                                                # 1 je Figur x 2 Figuren
    assert r["figs"][str(fid)]["state"] == "unvollstaendig" and r["set"]["state"] == "unvollstaendig" and r["set"]["figs_incomplete"] == 1
    r = client.post(f"/api/figuren/{fid}", json={"aktion": "komplett"}).json()
    assert r["figs"][str(fid)]["state"] == "komplett" and set(r["parts"].values()) == {0} and r["set"]["state"] == "offen"
    r = client.post(f"/api/figuren/{fid}", json={"aktion": "fehlt"}).json()
    assert r["figs"][str(fid)]["missing"] == 4 and r["set"]["state"] == "unvollstaendig"
    assert client.post(f"/api/figuren/{fid}", json={"aktion": "quatsch"}).status_code == 400


def test_mehrere_klicks_am_selben_teil_sind_eine_aenderung(neu, client, q):
    oid = neu()
    p = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND fig_num IS NULL AND spare = 0 AND color_id = 0", oid)[0]["id"]
    for m in (1, 2, 3):
        client.post(f"/api/teile/{p}", json={"missing": m})
    ch = q("SELECT id FROM changes WHERE owned_set_id = %s", oid)
    assert len(ch) == 1
    client.post(f"/verlauf/{ch[0]['id']}/rueckgaengig")
    assert q("SELECT missing FROM owned_parts WHERE id = %s", p)[0]["missing"] == 0     # zurück auf den Wert vor dem ersten Klick


def test_figur_aktion_rueckgaengig_stellt_teile_wieder_her(neu, client, q):
    oid = neu()
    fid = q("SELECT id FROM owned_minifigs WHERE owned_set_id = %s", oid)[0]["id"]
    kopf = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND part_num = '3626'", oid)[0]["id"]
    client.post(f"/api/teile/{kopf}", json={"missing": 1})
    client.post(f"/api/figuren/{fid}", json={"aktion": "komplett"})
    ch = q("SELECT id FROM changes WHERE owned_set_id = %s ORDER BY id DESC", oid)[0]["id"]
    client.post(f"/verlauf/{ch}/rueckgaengig")
    assert q("SELECT missing FROM owned_parts WHERE id = %s", kopf)[0]["missing"] == 1
    assert q("SELECT confirmed FROM owned_minifigs WHERE id = %s", fid)[0]["confirmed"] == 0


def test_bearbeiten_verschieben_und_rueckgaengig(neu, client, q):
    oid = neu()
    home, samm = (q("SELECT id FROM collections WHERE slug = %s", s)[0]["id"] for s in ("home", "sammlung"))
    r = client.post(f"/sets/{oid}/bearbeiten", data={"collection_id": samm, "description": "Notiz", "storage": "Regal 3", "purchase_price": "49,90", "purchase_date": "2026-01-02"})
    assert r.status_code == 303
    o = q("SELECT * FROM owned_sets WHERE id = %s", oid)[0]
    assert (o["collection_id"], o["storage"], o["purchase_price"], o["purchase_date"]) == (samm, "Regal 3", 49.9, "2026-01-02")
    client.post(f"/verlauf/{q('SELECT max(id) AS i FROM changes WHERE owned_set_id = %s', oid)[0]['i']}/rueckgaengig")
    o = q("SELECT * FROM owned_sets WHERE id = %s", oid)[0]
    assert (o["collection_id"], o["storage"], o["purchase_price"]) == (home, None, None)
    # Mehrere verschieben
    zwei = neu()
    client.post("/sets/verschieben", data={"ids": [oid, zwei], "collection_id": samm})
    assert {r["collection_id"] for r in q("SELECT collection_id FROM owned_sets WHERE id IN (%s, %s)", oid, zwei)} == {samm}
    client.post(f"/verlauf/{q('SELECT max(id) AS i FROM changes')[0]['i']}/rueckgaengig")
    assert {r["collection_id"] for r in q("SELECT collection_id FROM owned_sets WHERE id IN (%s, %s)", oid, zwei)} == {home}


def test_loeschen_und_wiederherstellen(neu, client, q):
    oid = neu()
    ordner = q("SELECT id FROM fields WHERE name = 'Anleitungs-Ordner'")[0]["id"]
    client.post(f"/api/sets/{oid}/feld", json={"feld": ordner, "wert": "7"})
    tag = q("SELECT id FROM tags WHERE name = 'Kiste A'")[0]["id"]
    client.post(f"/api/sets/{oid}", json={"art": "tag", "id": tag, "an": True})
    p = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND fig_num IS NULL AND spare = 0 AND color_id = 4", oid)[0]["id"]
    client.post(f"/api/teile/{p}", json={"missing": 1, "damaged": 1})
    vorher = q("SELECT count(*) AS n, sum(missing) AS m FROM owned_parts WHERE owned_set_id = %s", oid)[0]
    assert client.post(f"/sets/{oid}/loeschen").status_code == 303
    assert q("SELECT count(*) AS n FROM owned_parts WHERE owned_set_id = %s", oid)[0]["n"] == 0
    ch = q("SELECT id FROM changes WHERE owned_set_id = %s", oid)
    assert len(ch) == 1                                                     # ältere Einträge des Sets sind weg, nur "gelöscht" bleibt
    r = client.post(f"/verlauf/{ch[0]['id']}/rueckgaengig", headers={"referer": "http://testserver/"})
    assert r.headers["location"] == f"/sets/{oid}"
    assert q("SELECT count(*) AS n, sum(missing) AS m FROM owned_parts WHERE owned_set_id = %s", oid)[0] == vorher
    assert q("SELECT count(*) AS n FROM set_tags WHERE owned_set_id = %s", oid)[0]["n"] == 1
    assert q("SELECT num FROM field_values WHERE owned_set_id = %s AND field_id = %s", oid, ordner)[0]["num"] == 7
    assert q("SELECT count(*) AS n FROM owned_minifigs WHERE owned_set_id = %s", oid)[0]["n"] == 1
    assert client.get(f"/sets/{oid}").status_code == 200


def test_rueckgaengig_bei_fehlender_aenderung_meldet_sauber(client):
    assert client.post("/verlauf/99999999/rueckgaengig").status_code == 303


def test_inventar_neu_laden_behaelt_fehlteile(neu, client, q):
    oid = neu()
    p = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND fig_num IS NULL AND spare = 0 AND color_id = 0", oid)[0]["id"]
    client.post(f"/api/teile/{p}", json={"missing": 3})
    fid = q("SELECT id FROM owned_minifigs WHERE owned_set_id = %s", oid)[0]["id"]
    client.post(f"/api/figuren/{fid}", json={"aktion": "komplett"})
    assert client.post(f"/sets/{oid}/inventar").status_code == 303
    assert q("SELECT missing FROM owned_parts WHERE owned_set_id = %s AND fig_num IS NULL AND spare = 0 AND color_id = 0", oid)[0]["missing"] == 3
    assert q("SELECT confirmed FROM owned_minifigs WHERE owned_set_id = %s", oid)[0]["confirmed"] == 1
    assert q("SELECT count(*) AS n FROM owned_parts WHERE owned_set_id = %s", oid)[0]["n"] == 5
    client.post(f"/verlauf/{q('SELECT max(id) AS i FROM changes WHERE owned_set_id = %s', oid)[0]['i']}/rueckgaengig")
    assert q("SELECT count(*) AS n FROM owned_parts WHERE owned_set_id = %s", oid)[0]["n"] == 5


# ------------------------------------------------------------------ Fremdsets und Bilder
def test_fremdset_mit_bild_anlegen_und_aendern(client, q):
    r = client.post("/sets/anlegen", data={"art": "fremd", "brand": "CaDA", "name": "Testwagen", "number": "C61042", "num_parts": "3187", "collection_id": 1},
                    files={"bild": ("wagen.png", PNG, "image/png")})
    oid = r.headers["location"].rsplit("/", 1)[-1]
    m = q("SELECT m.* FROM sets_meta m JOIN owned_sets o ON o.set_num = m.set_num WHERE o.id = %s", oid)[0]
    assert m["is_custom"] == 1 and m["brand"] == "CaDA" and re.fullmatch(r"/upload/[0-9a-f]{20}\.png", m["image"])
    assert client.get(m["image"]).content == PNG
    seite = client.get(f"/sets/{oid}").text
    assert "building-instructions" not in seite and "Stammdaten ändern" in seite and "Inventar aus Katalog" not in seite
    r = client.post(f"/sets/{oid}/stammdaten", data={"brand": "Cobi", "name": "Testpanzer", "number": "2556", "year": "2022", "num_parts": "610", "image": m["image"]})
    assert r.status_code == 303
    m = q("SELECT m.* FROM sets_meta m JOIN owned_sets o ON o.set_num = m.set_num WHERE o.id = %s", oid)[0]
    assert (m["brand"], m["name"], m["number"], m["year"], m["num_parts"]) == ("Cobi", "Testpanzer", "2556", 2022, 610) and m["image"].startswith("/upload/")
    assert client.post(f"/sets/{oid}/inventar").status_code == 404           # Fremdsets haben kein Kataloginventar


def test_upload_lehnt_falsche_dateien_ab(client):
    r = client.post("/sets/anlegen", data={"art": "fremd", "name": "X", "collection_id": 1}, files={"bild": ("x.png", b"<script>alert(1)</script>", "image/png")})
    assert r.status_code == 400
    assert client.get("/upload/../../etc/passwd").status_code in (404, 400)
    assert client.get("/upload/abc.png").status_code == 404


def test_stammdaten_von_lego_sets_sind_nicht_aenderbar(neu, client):
    assert client.post(f"/sets/{neu()}/stammdaten", data={"name": "Hack"}).status_code == 404


# ------------------------------------------------------------------ Wunschliste
def test_wunsch_eol_und_kauf(client, q, monkeypatch):
    import datetime as dt
    r = client.post("/wunschliste/anlegen", data={"art": "lego", "set_num": "2000", "collection_id": "", "note": "zum Geburtstag"})
    assert r.status_code == 303
    w = q("SELECT id FROM wishes WHERE set_num = '2000-1'")[0]["id"]
    bald = (dt.date.today() + dt.timedelta(days=30)).isoformat()
    assert client.post(f"/wunschliste/{w}/bearbeiten", data={"eol_date": bald, "note": "x", "collection_id": ""}).status_code == 303
    t = client.get("/wunschliste").text
    assert 'class="set bald"' in t and "30 Tage" in t
    client.post(f"/wunschliste/{w}/bearbeiten", data={"eol_date": "2020-01-01"})
    assert 'class="set vorbei"' in client.get("/wunschliste").text
    assert client.post(f"/wunschliste/{w}/bearbeiten", data={"eol_date": "31.12.2026"}).status_code == 400
    fid = q("SELECT id FROM fields WHERE system = 'set_status'")[0]["id"]
    ovp = q("SELECT id FROM field_options WHERE field_id = %s AND name = 'OVP'", fid)[0]["id"]
    samm = q("SELECT id FROM collections WHERE slug = 'sammlung'")[0]["id"]
    r = client.post(f"/wunschliste/{w}/gekauft", data={"collection_id": samm, "purchase_price": "9.5", f"feld_{fid}": ovp})
    oid = r.headers["location"].rsplit("/", 1)[-1]
    o = q("SELECT * FROM owned_sets WHERE id = %s", oid)[0]
    assert (o["collection_id"], o["source"], o["purchase_price"]) == (samm, "Wunschliste", 9.5)
    assert q("SELECT count(*) AS n FROM owned_parts WHERE owned_set_id = %s", oid)[0]["n"] == 1
    assert q("SELECT option_id FROM field_values WHERE owned_set_id = %s AND field_id = %s", oid, fid)[0]["option_id"] == ovp
    assert q("SELECT count(*) AS n FROM wishes WHERE id = %s", w)[0]["n"] == 0


def test_eol_aus_der_liste(client, q):
    from app import catalog, db
    rows = catalog.parse_retired('"Theme","Subtheme","Set #","Set Name","Age","Piece Count","Retirement Date"\n'
                                 '"X","-","4000","Wunsch","6+","3","Dec 31, 2031"\n"X","-","5000","Kaputt","","","irgendwann"\n')
    assert rows == [("4000", "Wunsch", "2031-12-31")]
    with db.conn() as c:
        c.executemany("INSERT OR REPLACE INTO cat_retired VALUES (?,?,?)", rows)
    assert "EOL 31.12.2031" in client.get("/wunschliste", cookies={"ansicht": "tabelle"}).text
    with pytest.raises(ValueError):
        catalog.parse_retired("a,b,c\n1,2,3\n")


def test_unbekannter_wunsch_wird_abgelehnt(client, q):
    n = q("SELECT count(*) AS n FROM wishes")[0]["n"]
    client.post("/wunschliste/anlegen", data={"art": "lego", "set_num": "77777"})
    assert q("SELECT count(*) AS n FROM wishes")[0]["n"] == n


# ------------------------------------------------------------------ Sammlungen
def test_sammlungen_anlegen_umbenennen_loeschen(client, q, neu):
    assert client.post("/verwaltung/sammlung", data={"aktion": "neu", "name": "Zum Bauen"}).status_code == 303
    c = q("SELECT * FROM collections WHERE slug = 'zum-bauen'")[0]
    client.post("/verwaltung/sammlung", data={"aktion": "neu", "name": "zum bauen"})
    assert q("SELECT count(*) AS n FROM collections WHERE lower(name) = 'zum bauen'")[0]["n"] == 1
    client.post("/verwaltung/sammlung", data={"aktion": "speichern", "id": c["id"], "name": "OVP", "sort": "0"})
    assert q("SELECT name, slug, sort FROM collections WHERE id = %s", c["id"])[0] == {"name": "OVP", "slug": "zum-bauen", "sort": 0}
    oid = neu("2000", coll="zum-bauen")
    client.post("/verwaltung/sammlung", data={"aktion": "loeschen", "id": c["id"]})                     # ohne Ziel: bleibt
    assert q("SELECT count(*) AS n FROM collections WHERE id = %s", c["id"])[0]["n"] == 1
    home = q("SELECT id FROM collections WHERE slug = 'home'")[0]["id"]
    client.post("/verwaltung/sammlung", data={"aktion": "loeschen", "id": c["id"], "ziel": home})
    assert q("SELECT count(*) AS n FROM collections WHERE id = %s", c["id"])[0]["n"] == 0
    assert q("SELECT collection_id FROM owned_sets WHERE id = %s", oid)[0]["collection_id"] == home


def test_geloeschte_sammlung_kommt_beim_neustart_nicht_zurueck(client, q):
    from app import db
    client.post("/verwaltung/sammlung", data={"aktion": "neu", "name": "Kurz da"})
    cid = q("SELECT id FROM collections WHERE name = 'Kurz da'")[0]["id"]
    client.post("/verwaltung/sammlung", data={"aktion": "loeschen", "id": cid})
    n = q("SELECT count(*) AS n FROM collections")[0]["n"]
    db.init_schema()
    assert q("SELECT count(*) AS n FROM collections")[0]["n"] == n


# ------------------------------------------------------------------ Sortieren, Fehlteile, Ersatz
def spalte(html, n):
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html.split("<tbody>")[1].split("</tbody>")[0], re.S)
    return [re.sub(r"<[^>]+>", "", re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)[n]).strip() for r in rows]


def test_tabelle_sortiert_in_beide_richtungen(client):
    zahl = lambda xs: [int(x.replace(".", "")) for x in xs if x]
    ab = zahl(spalte(client.get("/?sort=teile", cookies={"ansicht": "tabelle"}).text, 6))
    auf = zahl(spalte(client.get("/?sort=teile&richtung=auf", cookies={"ansicht": "tabelle"}).text, 6))
    assert ab == sorted(ab, reverse=True) and auf == sorted(auf) and len(set(ab)) > 1
    t = client.get("/?sort=teile", cookies={"ansicht": "tabelle"}).text
    assert 'aria-sort="descending"' in t and "sort=teile&amp;richtung=auf" in t
    assert client.get("/?sort=unsinn&richtung=quer").status_code == 200


def test_ersatz_aus_gewaehlter_sammlung(client, q, neu, env):
    client.post("/verwaltung/sammlung", data={"aktion": "neu", "name": "Spender"})
    geber = neu("2000", coll="spender")                                      # 10x 3001 schwarz, nichts fehlt
    t = client.get("/fehlteile?quelle=spender", cookies={"ansicht": "tabelle"}).text
    assert f'href="/sets/{geber}"' in t and "10×" in t                       # B fehlen 2x 3001 schwarz
    assert "stecken in anderen Sets" in t
    # ohne Auswahl keine Spalte; andere Sammlung ohne das Teil -> kein Treffer für diesen Spender
    assert "Vorhanden in" not in client.get("/fehlteile").text
    assert f'href="/sets/{geber}"' not in client.get("/fehlteile?quelle=konvolut").text
    # ein Set, dem das Teil selbst fehlt, ist kein Spender
    p = q("SELECT id FROM owned_parts WHERE owned_set_id = %s", geber)[0]["id"]
    client.post(f"/api/teile/{p}", json={"missing": 1})
    assert f'href="/sets/{geber}" title' not in client.get("/fehlteile?quelle=spender").text
    client.post(f"/api/teile/{p}", json={"missing": 0})


def test_bricklink_export_enthaelt_nur_zuordenbare_teile(client):
    x = client.get("/fehlteile/bricklink.xml").text
    assert x.startswith("<INVENTORY>") and "<ITEMID>3001</ITEMID><COLOR>11</COLOR>" in x
    assert "Fehlt" in client.get("/fehlteile/export.csv").text


def test_statistik_zahlen(client, q):
    t = client.get("/statistik?c=sammlung").text
    n = q("SELECT count(*) AS n FROM owned_sets o JOIN collections c ON c.id = o.collection_id WHERE c.slug = 'sammlung'")[0]["n"]
    assert f"<b>{n}</b><span>Sets</span>" in t


# ------------------------------------------------------------------ Sicherung, Aufräumen
def test_sicherung_ist_lesbare_datenbank_und_alte_werden_entfernt(client, q, tmp_path, monkeypatch):
    from app import backup
    monkeypatch.setattr(backup, "KEEP", 2)
    for tag in ("2020-01-01", "2020-01-02", "2020-01-03"):
        backup.run(tag)
    namen = [f["name"] for f in backup.files()]
    assert namen == ["brickwart-2020-01-03.db.gz", "brickwart-2020-01-02.db.gz"]
    raw = tmp_path / "x.db"
    raw.write_bytes(gzip.decompress((backup.DIR / namen[0]).read_bytes()))
    c = sqlite3.connect(raw)
    assert c.execute("SELECT count(*) FROM owned_sets").fetchone()[0] == q("SELECT count(*) AS n FROM owned_sets")[0]["n"]
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert client.post("/verwaltung/sicherung").status_code == 303
    assert client.get(f"/verwaltung/sicherung/{namen[0]}").status_code == 200
    assert client.get("/verwaltung/sicherung/..%2Fbrickwart.db").status_code == 404


def test_aufraeumen_entfernt_nur_verwaiste_daten(client, q):
    r = client.post("/sets/anlegen", data={"art": "fremd", "name": "Wegwerf", "collection_id": 1}, files={"bild": ("a.png", PNG + b"1", "image/png")})
    oid = r.headers["location"].rsplit("/", 1)[-1]
    bild = q("SELECT m.image FROM sets_meta m JOIN owned_sets o ON o.set_num = m.set_num WHERE o.id = %s", oid)[0]["image"]
    client.post(f"/sets/{oid}/loeschen")
    sets_vorher = q("SELECT count(*) AS n FROM owned_sets")[0]["n"]
    client.post("/verwaltung/aufraeumen")
    assert q("SELECT count(*) AS n FROM sets_meta WHERE name = 'Wegwerf'")[0]["n"] == 0
    assert client.get(bild).status_code == 200                               # Bild bleibt, solange das Löschen rückgängig zu machen ist
    client.post(f"/verlauf/{q('SELECT max(id) AS i FROM changes')[0]['i']}/rueckgaengig")
    assert q("SELECT count(*) AS n FROM sets_meta WHERE name = 'Wegwerf'")[0]["n"] == 1      # Wiederherstellen bringt die Stammdaten zurück
    assert q("SELECT count(*) AS n FROM owned_sets")[0]["n"] == sets_vorher + 1
    assert q("SELECT count(*) AS n FROM sets_meta WHERE set_num NOT IN (SELECT set_num FROM owned_sets) AND set_num NOT IN (SELECT set_num FROM wishes)")[0]["n"] == 0


# ------------------------------------------------------------------ BrickLink-Preise
CREDS = {"BL_CONSUMER_KEY": "ck 1+x", "BL_CONSUMER_SECRET": "cs/ecret", "BL_TOKEN_VALUE": "tok~en", "BL_TOKEN_SECRET": "ts&ecret"}


def test_oauth_signatur_stimmt_mit_referenz():
    from app import prices
    h = prices.oauth_header("GET", "https://api.bricklink.com/api/store/v1/items/SET/75192-1/price",
                            {"guide_type": "sold", "new_or_used": "U", "currency_code": "EUR"}, CREDS, nonce="abc123", timestamp=1796500000)
    assert 'oauth_signature="C%2BWYD6ngCBKytLPVqa1OXFNm8V8%3D"' in h           # gegen oauthlib geprüft


def test_preise_abrufen_und_abbruch_bei_abgelehnten_zugangsdaten(client, q, monkeypatch):
    from app import prices
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    gesehen = []

    def antwort(request):
        gesehen.append(request)
        assert request.headers["authorization"].startswith('OAuth realm=""')
        neu = request.url.params["new_or_used"] == "N"
        if "/SET/3000-1/" in request.url.path:
            return httpx.Response(200, json={"meta": {"code": 404, "message": "not found"}, "data": {}})
        return httpx.Response(200, json={"meta": {"code": 200}, "data": {"avg_price": "150.0000" if neu else "89.5000", "total_quantity": 7}})
    assert prices.refresh(httpx.Client(transport=httpx.MockTransport(antwort))) > 0
    p = {r["set_num"]: r for r in q("SELECT * FROM set_prices")}
    assert (p["1000-1"]["used_sold"], p["1000-1"]["new_sold"], p["1000-1"]["used_qty"]) == (89.5, 150.0, 7)
    assert p["3000-1"]["used_sold"] is None and p["3000-1"]["error"] is None
    assert not any(k.startswith("X-") for k in p)                              # Fremdsets werden nicht angefragt
    assert prices.refresh(httpx.Client(transport=httpx.MockTransport(antwort))) == 0      # nichts fällig -> keine Anfragen
    assert "89,50" in client.get("/statistik").text or "Marktwert" in client.get("/statistik").text
    assert "89,50 €" in client.get("/?sort=wert", cookies={"ansicht": "tabelle"}).text
    # abgelehnte Zugangsdaten: sofort stoppen, nicht weiterfragen
    with __import__("app.db", fromlist=["db"]).conn() as c:
        c.execute("DELETE FROM set_prices")
    n = len(gesehen)
    prices.state["calls"] = 0
    assert prices.refresh(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"meta": {"code": 401, "message": "BAD_OAUTH"}})))) == 0
    assert "401" in prices.state["error"] and prices.state["calls"] == 1
    prices.state["error"] = ""


def test_ohne_zugangsdaten_passiert_nichts(client):
    from app import prices
    assert not prices.enabled() and prices.refresh() == 0
    assert "Nicht eingerichtet" in client.get("/verwaltung").text


# ------------------------------------------------------------------ Sammelalbum
def test_album_anbinden_und_figuren_zuordnen(client, monkeypatch):
    from app import album

    def get(url, timeout=5):
        if url == "http://album.test/api/state":
            return httpx.Response(200, json={"owned": {"9000-3": 2}, "wish": {}}, request=httpx.Request("GET", url))
        raise httpx.ConnectError("zu")
    monkeypatch.setattr(album.httpx, "get", get)
    assert client.post("/verwaltung/album", data={"url": "ftp://x"}).status_code == 303
    assert album.status()["konfiguriert"] is False
    client.post("/verwaltung/album", data={"url": "http://album.test/", "public_url": "https://album.example"})
    st = album.status()
    assert st["figuren"] == 1 and st["fehler"] == "" and st["public_url"] == "https://album.example"
    t = client.get("/minifiguren?c=album").text
    assert 'href="/minifiguren/fig-000001"' in t and "Album 2×" in t           # Albumschlüssel 9000-3 -> fig-000001 über den Katalog
    client.post("/verwaltung/album", data={"url": "http://tot.test"})
    assert "Keine Verbindung" in album.status()["fehler"]
    client.post("/verwaltung/album", data={"url": ""})
    assert album.status()["konfiguriert"] is False


# ------------------------------------------------------------------ Felder je Set
@pytest.fixture()
def F(q):
    """Zugriff auf Felder und Werte nach Namen: F.id('Anleitung'), F.opt('Anleitung', 'vorhanden'), F.wert(oid, 'Anleitung')"""
    class X:
        id = staticmethod(lambda name: q("SELECT id FROM fields WHERE name = %s", name)[0]["id"])
        opt = staticmethod(lambda feld, name: q("SELECT o.id FROM field_options o JOIN fields f ON f.id = o.field_id WHERE f.name = %s AND o.name = %s", feld, name)[0]["id"])

        @staticmethod
        def wert(oid, feld):
            r = q("SELECT v.num, v.text, o.name FROM field_values v JOIN fields f ON f.id = v.field_id LEFT JOIN field_options o ON o.id = v.option_id "
                  "WHERE v.owned_set_id = %s AND f.name = %s", oid, feld)
            return None if not r else (r[0]["name"] if r[0]["name"] is not None else r[0]["num"] if r[0]["num"] is not None else r[0]["text"])
    return X


def test_startfelder(q):
    assert [r["name"] for r in q("SELECT name FROM fields ORDER BY sort")] == ["Set-Status", "Anleitung", "Anleitungshefte", "Anleitungs-Ordner", "Exemplar", "Behalten"]
    assert [r["name"] for r in q("SELECT o.name FROM field_options o JOIN fields f ON f.id = o.field_id WHERE f.system = 'set_status' ORDER BY o.sort")] == ["OVP", "ungeprüft", "geprüft", "gebaut"]
    assert [r["name"] for r in q("SELECT o.name FROM field_options o JOIN fields f ON f.id = o.field_id WHERE f.name = 'Anleitung' ORDER BY o.sort")] == \
        ["nicht vorhanden", "vorhanden", "unvollständig", "beschädigt", "beschädigt & unvollständig"]


def test_felder_beim_anlegen_mit_vorbelegung(client, q, F):
    tg = q("SELECT id FROM tags WHERE name = 'Kiste A'")[0]["id"]
    r = client.post("/sets/anlegen", data={"art": "lego", "set_num": "3000", "collection_id": 1, f"feld_{F.id('Anleitung')}": F.opt("Anleitung", "beschädigt"),
                                           f"feld_{F.id('Anleitungs-Ordner')}": "12", f"feld_{F.id('Behalten')}": "1", "tags": [tg], "purchase_price": "19,99"})
    oid = r.headers["location"].rsplit("/", 1)[-1]
    assert (F.wert(oid, "Anleitung"), F.wert(oid, "Anleitungs-Ordner"), F.wert(oid, "Behalten")) == ("beschädigt", 12, 1)
    assert F.wert(oid, "Set-Status") == "ungeprüft"                          # nicht im Formular -> Vorbelegung
    assert q("SELECT count(*) AS n FROM set_tags WHERE owned_set_id = %s", oid)[0]["n"] == 1
    assert q("SELECT purchase_price FROM owned_sets WHERE id = %s", oid)[0]["purchase_price"] == 19.99
    assert client.post("/sets/anlegen", data={"art": "lego", "set_num": "3000", "collection_id": 1, f"feld_{F.id('Anleitungs-Ordner')}": "zwölf"}).status_code in (303, 400)


def test_set_status_bestimmt_ob_ein_set_komplett_sein_kann(neu, client, q, F):
    oid, fid = neu(), F.id("Set-Status")
    zustand = lambda: q("SELECT state FROM v_set_state WHERE id = %s", oid)[0]["state"]
    assert zustand() == "offen"
    r = client.post(f"/api/sets/{oid}/feld", json={"feld": fid, "wert": F.opt("Set-Status", "geprüft")}).json()
    assert r["set"]["state"] == "komplett" and r["anzeige"] == "geprüft"
    p = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND fig_num IS NULL AND spare = 0 AND color_id = 0", oid)[0]["id"]
    assert client.post(f"/api/teile/{p}", json={"missing": 1}).json()["set"]["state"] == "unvollstaendig"      # geprüft, aber Teil fehlt
    client.post(f"/api/teile/{p}", json={"missing": 0})
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": fid, "wert": F.opt("Set-Status", "ungeprüft")}).json()["set"]["state"] == "offen"
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": fid, "wert": F.opt("Set-Status", "gebaut")}).json()["set"]["state"] == "komplett"
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": fid, "wert": ""}).json()["set"]["state"] == "offen"            # leer
    # Rückgängig stellt Wert und Bestätigung wieder her
    client.post(f"/verlauf/{q('SELECT max(id) AS i FROM changes WHERE owned_set_id = %s', oid)[0]['i']}/rueckgaengig")
    assert F.wert(oid, "Set-Status") == "gebaut" and zustand() == "komplett"
    assert "Als komplett bestätigen" not in client.get(f"/sets/{oid}").text


def test_feldwerte_pruefen_und_anzeigen(neu, client, F):
    oid = neu()
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": F.id("Anleitungshefte"), "wert": "drei"}).status_code == 400
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": F.id("Anleitung"), "wert": "99999"}).status_code == 400
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": 99999, "wert": "1"}).status_code == 404
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": F.id("Anleitungshefte"), "wert": "3"}).json()["anzeige"] == "3"
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": F.id("Exemplar"), "wert": "#4"}).json()["anzeige"] == "#4"
    assert client.post(f"/api/sets/{oid}/feld", json={"feld": F.id("Behalten"), "wert": "1"}).json()["anzeige"] == "ja"
    assert F.wert(oid, "Behalten") == 1
    client.post(f"/api/sets/{oid}/feld", json={"feld": F.id("Behalten"), "wert": ""})
    assert F.wert(oid, "Behalten") is None


def test_exemplar_nummer_automatisch_und_aenderbar(client, q, F):
    def anlegen(coll):
        r = client.post("/sets/anlegen", data={"art": "lego", "set_num": "4000", "collection_id": q("SELECT id FROM collections WHERE slug = %s", coll)[0]["id"]})
        return r.headers["location"].rsplit("/", 1)[-1]
    eins = anlegen("home")
    assert F.wert(eins, "Exemplar") is None                                 # einzeln: keine Nummer
    zwei = anlegen("sammlung")
    assert {F.wert(eins, "Exemplar"), F.wert(zwei, "Exemplar")} == {1, 2}  # über Sammlungen hinweg
    client.post(f"/api/sets/{zwei}/feld", json={"feld": F.id("Exemplar"), "wert": "7"})
    drei = anlegen("home")
    assert sorted(F.wert(x, "Exemplar") for x in (eins, zwei, drei)) == [1, 2, 7]       # nächste freie Nummer, vergebene bleiben
    assert "<small>#7</small>" in client.get("/?q=4000", cookies={"ansicht": "tabelle"}).text


def test_mehrere_sets_auf_einmal_aendern_und_rueckgaengig(neu, client, q, F):
    a, b = neu(), neu()
    fid = F.id("Anleitung")
    client.post(f"/api/sets/{a}/feld", json={"feld": fid, "wert": F.opt("Anleitung", "beschädigt")})
    r = client.post("/sets/aendern", data={"ids": [a, b], "feld": fid, f"wert_{fid}": F.opt("Anleitung", "vorhanden")})
    assert r.status_code == 303 and (F.wert(a, "Anleitung"), F.wert(b, "Anleitung")) == ("vorhanden", "vorhanden")
    client.post(f"/verlauf/{q('SELECT max(id) AS i FROM changes')[0]['i']}/rueckgaengig")
    assert (F.wert(a, "Anleitung"), F.wert(b, "Anleitung")) == ("beschädigt", None)
    o = F.id("Anleitungs-Ordner")
    client.post("/sets/aendern", data={"ids": [a, b], "feld": o, f"wert_{o}": "abc"})                 # ungültig: nichts ändert sich
    assert F.wert(a, "Anleitungs-Ordner") is None
    client.post("/sets/aendern", data={"ids": [a, b], "feld": o, f"wert_{o}": "31"})
    assert (F.wert(a, "Anleitungs-Ordner"), F.wert(b, "Anleitungs-Ordner")) == (31, 31)


def test_filter_und_sortierung_nach_feldern(neu, client, q, F):
    a, b = neu(), neu()
    fid, o = F.id("Anleitung"), F.id("Anleitungs-Ordner")
    client.post("/sets/aendern", data={"ids": [a], "feld": fid, f"wert_{fid}": F.opt("Anleitung", "unvollständig")})
    client.post("/sets/aendern", data={"ids": [a], "feld": o, f"wert_{o}": "29"})
    t = client.get(f"/?f{fid}={F.opt('Anleitung', 'unvollständig')}", cookies={"ansicht": "tabelle"}).text
    assert f'/sets/{a}"' in t and f'/sets/{b}"' not in t
    t = client.get(f"/?f{o}=29").text
    assert f'/sets/{a}"' in t and f'/sets/{b}"' not in t
    leer = client.get(f"/?f{o}=leer&sort=neu").text
    assert f'/sets/{b}"' in leer and f'/sets/{a}"' not in leer
    for richtung in ("auf", "ab"):
        assert client.get(f"/?sort=feld{fid}&richtung={richtung}", cookies={"ansicht": "tabelle"}).status_code == 200
        assert client.get(f"/?sort=feld{o}&richtung={richtung}").status_code == 200
    werte = [x for x in spalte(client.get(f"/?sort=feld{o}&richtung=ab", cookies={"ansicht": "tabelle"}).text, 11) if x]
    assert werte == sorted(werte, key=int, reverse=True) and werte[0] in ("31", "29")
    assert "Anleitung: alle" in client.get("/").text and "Anleitungs-Ordner 29" in client.get("/").text


def test_felder_verwalten(client, q, neu, F):
    P = lambda **d: client.post("/verwaltung/feld", data=d)
    P(aktion="neu", name="Zustand Karton", type="auswahl")
    fid = F.id("Zustand Karton")
    for w in ("gut", "eingedrückt"):
        P(aktion="wert_neu", id=fid, name=w)
    oid = neu()
    opt = F.opt("Zustand Karton", "eingedrückt")
    client.post(f"/api/sets/{oid}/feld", json={"feld": fid, "wert": opt})
    P(aktion="wert_speichern", id=fid, option_id=opt, name="beschädigt", color="warn", sort="1", standard="1")
    assert F.wert(oid, "Zustand Karton") == "beschädigt"
    assert q("SELECT color, standard FROM field_options WHERE id = %s", opt)[0] == {"color": "warn", "standard": 1}
    P(aktion="speichern", id=fid, name="Karton", guest="1", in_table="1", sort="9")
    assert q("SELECT name, guest, in_table FROM fields WHERE id = %s", fid)[0] == {"name": "Karton", "guest": 1, "in_table": 1}
    assert "Karton: alle" in client.get("/").text and ">Karton<" in client.get("/", cookies={"ansicht": "tabelle"}).text
    P(aktion="wert_loeschen", id=fid, option_id=opt)
    assert F.wert(oid, "Karton") is None                                    # Wert gelöscht -> Set bei diesem Feld leer
    P(aktion="loeschen", id=fid)
    assert q("SELECT count(*) AS n FROM fields WHERE id = %s", fid)[0]["n"] == 0
    # Felder mit eingebauter Funktion bleiben
    P(aktion="loeschen", id=F.id("Set-Status"))
    P(aktion="loeschen", id=F.id("Exemplar"))
    assert q("SELECT count(*) AS n FROM fields WHERE system IS NOT NULL")[0]["n"] == 2
    P(aktion="neu", name="Anleitung", type="text")                           # doppelter Name
    assert q("SELECT count(*) AS n FROM fields WHERE name = 'Anleitung'")[0]["n"] == 1


def test_gilt_als_geprueft_laesst_sich_je_wert_umstellen(neu, client, q, F):
    oid, fid, ovp = neu(), F.id("Set-Status"), F.opt("Set-Status", "OVP")
    client.post(f"/api/sets/{oid}/feld", json={"feld": fid, "wert": ovp})
    assert q("SELECT state FROM v_set_state WHERE id = %s", oid)[0]["state"] == "komplett"
    client.post("/verwaltung/feld", data={"aktion": "wert_speichern", "id": fid, "option_id": ovp, "name": "OVP", "color": "", "sort": "1"})
    assert q("SELECT state FROM v_set_state WHERE id = %s", oid)[0]["state"] == "offen"
    client.post("/verwaltung/feld", data={"aktion": "wert_speichern", "id": fid, "option_id": ovp, "name": "OVP", "color": "", "sort": "1", "confirms": "1"})
    assert q("SELECT state FROM v_set_state WHERE id = %s", oid)[0]["state"] == "komplett"


def test_umstellung_alter_status_und_tags(client, q, env, neu, F):
    from app import db
    zwilling = neu("2000")                                                   # zweites Exemplar von 2000-1 ohne Nummer
    x = neu("3000")
    with db.conn() as c:
        c.execute("DELETE FROM field_values WHERE owned_set_id IN (%s, %s, %s, %s, %s)", (env["A"], env["B"], env["C"], x, zwilling))
        for n in ("# OVP / zum bauen", "BA beschädigt/unvollständig", "Sonderfall"):
            c.execute("INSERT OR IGNORE INTO statuses (name) VALUES (%s)", (n,))
        for n in ("Anleitung #07", "Anleitung #09", "3 Anleitungen", "BEHALTEN!", "Frei gewählt"):
            c.execute("INSERT OR IGNORE INTO tags (name) VALUES (%s)", (n,))
        c.execute("INSERT INTO set_statuses SELECT %s, id FROM statuses WHERE name IN ('# OVP / zum bauen', 'BA beschädigt/unvollständig', 'Anleitung vorhanden', 'Sonderfall')", (x,))
        c.execute("INSERT INTO set_statuses SELECT %s, id FROM statuses WHERE name = '# OVP / zum bauen'", (zwilling,))
        c.execute("INSERT INTO set_tags SELECT %s, id FROM tags WHERE name IN ('Anleitung #07', 'Anleitung #09', '3 Anleitungen', 'BEHALTEN!', 'Frei gewählt')", (x,))
    seite = client.get("/verwaltung").text
    assert "Alte Status und Tags in Felder umstellen" in seite and "Set-Status → OVP" in seite and "zugleich „vorhanden“ und „beschädigt“" in seite
    assert client.post("/verwaltung/umstellung").status_code == 303
    assert (F.wert(env["A"], "Set-Status"), F.wert(env["A"], "Anleitung")) == ("geprüft", "vorhanden")        # war "Set komplett" + "Anleitung vorhanden"
    assert (F.wert(env["B"], "Set-Status"), F.wert(env["B"], "Anleitung")) == ("geprüft", "nicht vorhanden")
    assert (F.wert(env["C"], "Set-Status"), F.wert(env["C"], "Anleitung")) == ("ungeprüft", "nicht vorhanden")
    assert q("SELECT state FROM v_set_state WHERE id = %s", env["B"])[0]["state"] == "unvollstaendig"         # geprüft, aber 2 Teile fehlen
    assert (F.wert(x, "Set-Status"), F.wert(x, "Anleitung")) == ("OVP", "beschädigt & unvollständig")
    assert (F.wert(zwilling, "Set-Status"), F.wert(zwilling, "Anleitung")) == ("OVP", "vorhanden")           # OVP ohne Anleitungs-Status: Anleitung liegt bei
    assert (F.wert(x, "Anleitungshefte"), F.wert(x, "Anleitungs-Ordner"), F.wert(x, "Behalten")) == (3, 7, 1)
    assert F.wert(env["A"], "Exemplar") == 1 and F.wert(env["C"], "Exemplar") == 1                          # aus Tag "#1"
    assert F.wert(zwilling, "Exemplar") not in (None, 1)                                                     # Mehrfach-Exemplar nachnummeriert
    assert sorted(F.wert(i, "Exemplar") for i in (env["A"], env["B"]))[0] == 1
    # alte Status sind weg, unbekannte wurden Tags, freie Tags bleiben, überführte Tags sind entfernt
    assert q("SELECT count(*) AS n FROM statuses")[0]["n"] == 0 and q("SELECT count(*) AS n FROM set_statuses")[0]["n"] == 0
    tags = {r["name"] for r in q("SELECT t.name FROM set_tags st JOIN tags t ON t.id = st.tag_id WHERE st.owned_set_id = %s", x)}
    assert tags == {"Sonderfall", "Frei gewählt"}
    assert {r["name"] for r in q("SELECT name FROM tags")} >= {"Kiste A", "Frei gewählt", "Sonderfall"}
    assert not q("SELECT 1 AS x FROM tags WHERE name LIKE 'Anleitung #%' OR name = '#1' OR name = 'BEHALTEN!'")
    seite = client.get("/verwaltung").text
    assert "Alte Status und Tags in Felder umstellen" not in seite           # nichts mehr offen
    assert client.get("/statistik").status_code == 200 and "Set-Status" in client.get("/statistik").text


# ------------------------------------------------------------------ Anmeldung: Gäste lesen, Angemeldete ändern
@pytest.fixture()
def gast(client, monkeypatch, neu, q):
    """Passwort aktiv, nicht angemeldet. Gibt ein Set mit Kaufdaten und Fehlteil zurück."""
    from app import main
    oid = neu(purchase_price="987,65")
    client.post(f"/sets/{oid}/bearbeiten", data={"collection_id": 1, "description": "Geheime Notiz", "storage": "Tresor", "purchase_price": "987,65"})
    p = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND fig_num IS NULL AND spare = 0 AND color_id = 0", oid)[0]["id"]
    client.post(f"/api/teile/{p}", json={"missing": 1})
    monkeypatch.setattr(main, "PASSWORD", "geheim")
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    client.cookies.clear()
    yield {"set": oid, "teil": p}
    client.cookies.clear()


def test_gast_darf_lesen_aber_sieht_nichts_privates(client, gast):
    for url in ["/", "/minifiguren", "/minifiguren/fig-000001", "/fehlteile", "/fehlteile/export.csv", "/statistik", "/wunschliste", f"/sets/{gast['set']}"]:
        assert client.get(url).status_code == 200, url
    t = client.get(f"/sets/{gast['set']}").text
    for privat in ("Geheime Notiz", "Tresor", "987,65", "987.65", "Letzte Änderungen", "Set löschen", "data-step", "data-fig-aktion", "data-feld", "Anleitungs-Ordner", "Verwaltung</a>"):
        assert privat not in t, privat
    assert "1 fehlt" in t and "Anmelden" in t                                # Zustand bleibt sichtbar
    assert "Set hinzufügen" not in client.get("/").text
    assert "Kaufpreise" not in client.get("/statistik").text
    assert "data-dialog" not in client.get("/wunschliste").text
    assert "0 Sets" in client.get("/?q=Geheime").text                        # Notizen sind für Gäste nicht durchsuchbar


def test_gast_kann_nichts_aendern(client, gast, q):
    assert client.post(f"/api/teile/{gast['teil']}", json={"missing": 3}).status_code == 401
    assert client.post(f"/api/sets/{gast['set']}/feld", json={"feld": 1, "wert": "1"}).status_code == 401
    for url, data in [(f"/sets/{gast['set']}/loeschen", {}), ("/sets/verschieben", {"ids": [gast["set"]], "collection_id": 2}), ("/sets/anlegen", {"art": "lego", "set_num": "1000", "collection_id": 1}),
                      ("/wunschliste/anlegen", {"art": "lego", "set_num": "2000"}), ("/verwaltung/sammlung", {"aktion": "neu", "name": "Gast"}),
                      ("/verwaltung/aufraeumen", {}), ("/verwaltung/sicherung", {}), ("/verlauf/1/rueckgaengig", {})]:
        r = client.post(url, data=data)
        assert r.status_code == 303 and r.headers["location"] == "/login", url
    assert q("SELECT missing FROM owned_parts WHERE id = %s", gast["teil"])[0]["missing"] == 1
    assert q("SELECT count(*) AS n FROM owned_sets WHERE id = %s", gast["set"])[0]["n"] == 1
    assert q("SELECT count(*) AS n FROM collections WHERE name = 'Gast'")[0]["n"] == 0


def test_verwaltung_verlauf_und_sicherungen_nur_nach_anmeldung(client, gast):
    for url in ["/verwaltung", "/verlauf", "/sets/neu", "/verwaltung/sicherung/brickwart-2020-01-03.db.gz"]:
        r = client.get(url)
        assert r.status_code == 303 and r.headers["location"].startswith("/login?weiter="), url
    assert client.post("/login", data={"password": "falsch", "weiter": "/verwaltung"}).status_code == 401
    r = client.post("/login", data={"password": "geheim", "weiter": "/verwaltung"})
    assert r.status_code == 303 and r.headers["location"] == "/verwaltung"
    assert client.get("/verwaltung").status_code == 200
    t = client.get(f"/sets/{gast['set']}").text
    assert "Geheime Notiz" in t and "data-step" in t and "Abmelden" in client.get("/").text
    assert client.post(f"/api/teile/{gast['teil']}", json={"missing": 2}).json()["missing"] == 2
    assert client.post("/logout").headers["location"] == "/"
    assert client.get("/verwaltung").status_code == 303


def test_anmeldung_leitet_nicht_auf_fremde_seiten(client, gast):
    for boese in ["https://evil.example", "//evil.example", "/\\evil.example"]:
        client.cookies.clear()
        assert client.post("/login", data={"password": "geheim", "weiter": boese}).headers["location"] == "/"


def test_gaeste_aussperren_mit_guests_read_0(client, gast, monkeypatch):
    from app import main
    monkeypatch.setattr(main, "GUESTS_READ", False)
    assert client.get("/").status_code == 303 and client.get("/").headers["location"].startswith("/login")
    assert client.get("/healthz").status_code == 200 and client.get("/static/app.css").status_code == 200 and client.get("/login").status_code == 200
    assert client.post("/login", data={"password": "geheim"}).status_code == 303
    assert client.get("/").status_code == 200


def test_aenderungen_von_fremden_webseiten_werden_abgewiesen(client, neu, q):
    oid = neu()                                                              # ohne Passwort: früher ungeschützt
    r = client.post(f"/sets/{oid}/loeschen", headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and q("SELECT count(*) AS n FROM owned_sets WHERE id = %s", oid)[0]["n"] == 1
    tag = q("SELECT id FROM tags LIMIT 1")[0]["id"]
    an = {"art": "tag", "id": tag, "an": True}
    assert client.post(f"/api/sets/{oid}", json=an, headers={"origin": "http://192.168.1.99:8080"}).status_code == 403
    assert client.post(f"/api/sets/{oid}", json=an, headers={"origin": "http://testserver"}).status_code == 200
    assert client.post(f"/api/sets/{oid}", json={**an, "an": False}).status_code == 200      # ohne Origin (z. B. curl) wie bisher


# ------------------------------------------------------------------ Teileliste als Tabelle
def test_teileliste_als_tabelle(client, neu, q):
    oid = neu()
    p = q("SELECT id FROM owned_parts WHERE owned_set_id = %s AND fig_num IS NULL AND spare = 0", oid)[0]["id"]
    client.post(f"/api/teile/{p}", json={"missing": 1})
    t = client.get(f"/sets/{oid}").text
    assert 'class="teile"' in t and "teiltabelle" not in t                    # Standard bleiben die Kacheln
    assert 'data-ansicht-fuer="teile"' in t
    client.cookies.set("teileansicht", "tabelle")
    t = client.get(f"/sets/{oid}").text
    assert "teiltabelle" in t and 'class="teile"' not in t                    # auch die Teile der Figuren
    assert f'<tr class="teil fehlt"\n    data-id="{p}"' in t and "1 fehlt" in t
    assert t.count('<tr class="teil') == q("SELECT count(*) AS n FROM owned_parts WHERE owned_set_id = %s", oid)[0]["n"]
    assert 'data-step="1" data-kind="missing"' in t and 'data-zeile="missing"' in t
    assert "teiltabelle" in client.get("/minifiguren/fig-000001").text
    assert "teiltabelle" not in client.get("/").text                          # Übersichten haben ihren eigenen Schalter
    client.cookies.delete("teileansicht")


def test_teiltabelle_fuer_gaeste_ohne_knoepfe(client, gast):
    client.cookies.set("teileansicht", "tabelle")
    t = client.get(f"/sets/{gast['set']}").text
    assert "teiltabelle" in t and "data-step" not in t and '<td class="zahl" data-l="fehlt">1</td>' in t
    client.cookies.delete("teileansicht")


def test_umstellung_laeuft_beim_start_von_selbst(client, q, neu, F):
    from app import backup, db, felder
    x = neu("3000")
    with db.conn() as c:
        c.execute("DELETE FROM field_values WHERE owned_set_id = %s", (x,))
        c.execute("INSERT OR IGNORE INTO statuses (name) VALUES ('Set geprüft und gebaut')")
        c.execute("INSERT INTO set_statuses SELECT %s, id FROM statuses WHERE name = 'Set geprüft und gebaut'", (x,))
    b = felder.umstellung_auto()                                             # das ruft der Start der App auf
    assert b and (backup.DIR / b["sicherung"]).exists() and "vor-umstellung" in b["sicherung"]
    assert F.wert(x, "Set-Status") == "gebaut" and F.wert(x, "Anleitung") == "nicht vorhanden"
    assert q("SELECT count(*) AS n FROM set_statuses")[0]["n"] == 0
    seite = client.get("/verwaltung").text
    assert "automatisch in Felder umgestellt" in seite and "Jetzt umstellen" not in seite
    assert client.get(f"/verwaltung/sicherung/{b['sicherung']}").status_code == 200
    assert felder.umstellung_auto() is None                                  # zweiter Start: nichts mehr zu tun


def test_burgermenue_und_einklappbare_filter(client):
    t = client.get("/").text
    assert 'class="burger" aria-expanded="false" aria-controls="menue"' in t and 'id="menue"' in t
    assert t.index('id="menue"') < t.index('aria-label="Hauptnavigation"') < t.index("data-thema-schalter")   # Menü und Design-Schalter liegen im Klappbereich
    assert 'data-filterknopf aria-expanded="false" aria-controls="filter-mehr"' in t and "filterknopf\">Filter</button>" not in t
    t = client.get("/?zustand=komplett&thema=City").text
    assert 'Filter<span class="zahl">2</span>' in t                          # Zahl der gesetzten Filter am Knopf


def test_set_hinzufuegen_im_menue_und_in_serie(client, q, F):
    t = client.get("/").text
    assert '<a href="/sets/neu" >Set hinzufügen</a>' in t and 'href="/" aria-current="page"' in t
    t = client.get("/sets/neu").text
    assert '<a href="/sets/neu" aria-current="page">Set hinzufügen</a>' in t and 'href="/" >Sets</a>' in t
    assert 'name="weiter" value="1" data-serie >' in t and "data-vorgabe" not in t and "Set anlegen" in t
    cid = q("SELECT id FROM collections WHERE slug = 'konvolut'")[0]["id"]
    fa, tag = F.id("Anleitung"), q("SELECT id FROM tags LIMIT 1")
    daten = {"art": "lego", "set_num": "1000", "collection_id": cid, "weiter": "1", f"feld_{fa}": F.opt("Anleitung", "beschädigt"),
             "purchase_date": "2026-12-01", "purchase_location": "Flohmarkt", "purchase_price": "12,50"}
    if tag:
        daten["tags"] = [tag[0]["id"]]
    r = client.post("/sets/anlegen", data=daten)
    assert r.status_code == 303 and r.headers["location"] == "/sets/neu"                     # bleibt im Formular
    t = client.get("/sets/neu").text
    oid = q("SELECT id FROM owned_sets ORDER BY created_at DESC, rowid DESC LIMIT 1")[0]["id"]
    assert f'angelegt.  <a href="/sets/{oid}">Ansehen</a>' in t or f'<a href="/sets/{oid}">Ansehen</a>' in t
    assert "data-serie checked" in t and "Anlegen und weiter" in t and "Bisher 1 Set in dieser Runde" in t
    vor = t.split("data-vorgabe='")[1].split("'")[0]
    assert "Flohmarkt" in vor and "2026-12-01" in vor and f'"collection_id": "{cid}"' in vor and "12,50" not in vor   # der Preis gilt nur für das eine Set
    client.post("/sets/anlegen", data={**daten, "set_num": "2000"})
    assert "Bisher 2 Sets in dieser Runde" in client.get("/sets/neu").text
    daten.pop("weiter")
    r = client.post("/sets/anlegen", data={**daten, "set_num": "3000"})                        # Schalter aus: zum Set, Runde beendet
    assert r.headers["location"].startswith("/sets/") and r.headers["location"] != "/sets/neu"
    assert "data-vorgabe" not in client.get("/sets/neu").text


def test_gast_sieht_set_hinzufuegen_nicht_im_menue(client, gast):
    assert "Set hinzufügen" not in client.get("/").text


# ------------------------------------------------------------------ Händlerangebote für die Wunschliste
def _bf(offers, url="https://brickfact.com/de-de/sets/x-1000"):
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": [], "structuredContent": {"offers": offers, "comparison_url": url}}})


def test_haendlerangebote_top2_auch_ohne_versandpreis(client, q):
    from app import angebote, db
    assert angebote.set_id("75429-1") == 75429 and angebote.set_id("75429-2") is None and angebote.set_id("X-abc") is None
    cid = q("SELECT id FROM collections LIMIT 1")[0]["id"]
    client.post("/wunschliste/anlegen", data={"art": "lego", "set_num": "1000", "collection_id": cid})
    client.post("/wunschliste/anlegen", data={"art": "fremd", "name": "Fremdwunsch", "collection_id": cid})
    fragen = []

    def antwort(req):
        a = json.loads(req.content)["params"]["arguments"]
        fragen.append(a)
        assert a["market"] == "DE" and isinstance(a["set_id"], int)
        return _bf([{"retailer": "Teuer", "item_price": 99.0, "shipping": 0, "total": 99.0},
                    {"retailer": "Mit Versand", "item_price": 79.99, "shipping": 4.99, "total": 84.98, "feed_updated_at": "2026-12-06T18:20:10.000Z"},
                    {"retailer": "Ohne Versandangabe", "item_price": 80.0, "shipping": None, "total": None},
                    {"retailer": "Kaputt", "item_price": None}])
    n = angebote.refresh(httpx.Client(transport=httpx.MockTransport(antwort)))
    assert n == len(fragen) and {"set_id": 1000, "market": "DE", "language": "de"} in fragen          # Fremdsets werden nicht gefragt
    r = q("SELECT * FROM wish_offers WHERE set_num = '1000-1'")[0]
    assert r["anzahl"] == 3 and r["bestpreis"] == 80.0 and r["comparison_url"].startswith("https://brickfact.com/")
    t = client.get("/wunschliste").text
    assert t.index("Ohne Versandangabe") < t.index("Mit Versand") and "zzgl. Versand" in t and "84,98" in t        # ohne Versandpreis trotzdem dabei
    assert 'class="angebot" href="https://brickfact.com/de-de/sets/x-1000" target="_blank"' in t and ">Teuer<" not in t    # nur die besten zwei
    assert "Nach Bestpreis" in t and client.get("/wunschliste?sort=preis").status_code == 200
    client.cookies.set("ansicht", "tabelle")
    assert "Günstigste Angebote" in client.get("/wunschliste").text
    client.cookies.delete("ansicht")
    assert angebote.refresh(httpx.Client(transport=httpx.MockTransport(antwort))) == 0                 # heute schon gefragt
    with db.conn() as c:
        c.execute("UPDATE wish_offers SET fetched_at = '2026-01-01T00:00:00'")
    stopp = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(429, headers={"Retry-After": "600"})))
    assert angebote.refresh(stopp) == 0 and "429" in angebote.state["error"]                           # Dienst bremst: Lauf endet, alter Stand bleibt
    assert q("SELECT bestpreis FROM wish_offers WHERE set_num = '1000-1'")[0]["bestpreis"] == 80.0
    assert "Preisabruf abgebrochen" in client.get("/wunschliste").text
    kaputt = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
    angebote.refresh(kaputt)                                                                           # Fehler je Set: Angebote bleiben stehen
    r = q("SELECT * FROM wish_offers WHERE set_num = '1000-1'")[0]
    assert r["error"] and r["bestpreis"] == 80.0
    r = client.post("/verwaltung/angebote", data={"aktion": "schalten"}, headers={"referer": "http://testserver/verwaltung"})
    assert r.status_code == 303 and "Abruf einschalten" in client.get("/verwaltung").text
    with db.conn() as c:
        assert angebote.aktiv(c) is False
    client.post("/verwaltung/angebote", data={"aktion": "schalten", "aktiv": "1"})
    wid = q("SELECT id FROM wishes WHERE set_num = '1000-1'")[0]["id"]
    client.post(f"/wunschliste/{wid}/loeschen")
    angebote.refresh(httpx.Client(transport=httpx.MockTransport(antwort)))
    assert not q("SELECT 1 FROM wish_offers WHERE set_num = '1000-1'")                                 # entfernte Wünsche werden aufgeräumt


def test_gaeste_sehen_keine_haendlerpreise(client, q, gast):
    from app import db
    with db.conn() as c:
        sn = c.execute("SELECT set_num FROM wishes LIMIT 1").fetchone()
        if not sn:
            c.execute("INSERT INTO wishes (set_num) VALUES ('2000-1')")
        sn = c.execute("SELECT set_num FROM wishes LIMIT 1").fetchone()["set_num"]
        c.execute("INSERT OR REPLACE INTO wish_offers (set_num, offers, anzahl, bestpreis, fetched_at) VALUES (%s, %s, 1, 12.34, '2026-12-06T10:00:00')",
                  (sn, json.dumps([{"retailer": "Geheimladen", "item_price": 12.34, "shipping": 0, "total": 12.34}])))
    t = client.get("/wunschliste").text
    assert "Geheimladen" not in t and "12,34" not in t and "Preise aktualisieren" not in t and "Nach Bestpreis" not in t


def test_verbindungstest_brickfact(client, q, monkeypatch):
    from app import angebote
    cid = q("SELECT id FROM collections LIMIT 1")[0]["id"]
    client.post("/wunschliste/anlegen", data={"art": "lego", "set_num": "1000", "collection_id": cid})
    werkzeuge = httpx.Response(200, json={"result": {"tools": [{"name": "search_sets"}, {"name": "get_set_offers"}]}})

    def gut(req):
        return werkzeuge if json.loads(req.content)["method"] == "tools/list" else _bf([{"retailer": "Laden", "item_price": 9.5, "shipping": None}])
    vorher = q("SELECT count(*) AS n FROM wish_offers")[0]["n"]
    ok, text = angebote.test(httpx.Client(transport=httpx.MockTransport(gut)))
    assert ok and "funktioniert" in text and "9,50 € bei Laden zzgl. Versand" in text
    assert q("SELECT count(*) AS n FROM wish_offers")[0]["n"] == vorher                               # der Test speichert nichts
    for antwort, erwartet in ((lambda r: httpx.Response(429, headers={"Retry-After": "120"}), "bremst"),
                              (lambda r: httpx.Response(503), "HTTP 503"),
                              (lambda r: httpx.Response(200, json={"result": {"tools": [{"name": "search_sets"}]}}), "nicht mehr an"),
                              (lambda r: httpx.Response(200, text="<html>Wartung</html>"), "nicht in der erwarteten Form")):
        ok, text = angebote.test(httpx.Client(transport=httpx.MockTransport(antwort)))
        assert not ok and erwartet in text, text

    def aus(req):
        raise httpx.ConnectError("keine Verbindung")
    ok, text = angebote.test(httpx.Client(transport=httpx.MockTransport(aus)))
    assert not ok and "nicht erreichbar" in text
    monkeypatch.setattr(angebote, "test", lambda: (True, "Brickfact funktioniert (12 ms)."))
    r = client.post("/verwaltung/angebote", data={"aktion": "test"})
    assert r.status_code == 303 and r.headers["location"] == "/verwaltung#angebote"
    t = client.get("/verwaltung").text
    assert "Brickfact funktioniert (12 ms)." in t and "Verbindung testen" in t


def test_haendlerpreise_bei_neuer_installation_aus(client, q):
    from app import angebote, db
    with db.conn() as c:
        c.execute("DELETE FROM wish_offers")
        c.execute("DELETE FROM settings WHERE key = 'angebote_aktiv'")
        assert angebote.aktiv(c) is False                                    # nichts gewählt, nichts abgerufen: aus
        c.execute("INSERT OR IGNORE INTO sets_meta (set_num, number, name) VALUES ('1000-1', '1000', 'x')")
        c.execute("INSERT INTO wish_offers (set_num, offers, fetched_at) VALUES ('1000-1', '[]', '2026-12-06T10:00:00')")
        assert angebote.aktiv(c) is True                                     # wurde schon genutzt: bleibt an
        c.execute("DELETE FROM wish_offers")
    t = client.get("/wunschliste").text
    assert "Preise aktualisieren" not in t and "Nach Bestpreis" not in t
    assert "Abruf einschalten" in client.get("/verwaltung").text


def test_umbenennung_uebernimmt_alte_datenbank_und_sicherungen(client, q, tmp_path, monkeypatch):
    import sqlite3 as sq
    from app import backup, db
    alt = "brick" + "vault"
    # Datenbank unter dem früheren Namen samt Schreibprotokoll wird übernommen
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    c = sq.connect(tmp_path / f"{alt}.db")
    c.execute("PRAGMA journal_mode = WAL")
    c.execute("CREATE TABLE probe (x)")
    c.execute("INSERT INTO probe VALUES (42)")
    c.commit()
    assert (tmp_path / f"{alt}.db-wal").exists()
    kopie = tmp_path / "wal"
    kopie.write_bytes((tmp_path / f"{alt}.db-wal").read_bytes())            # wie nach einem harten Stopp: WAL liegt noch daneben
    c.close()
    (tmp_path / f"{alt}.db-wal").write_bytes(kopie.read_bytes())
    kopie.unlink()
    assert db.uebernehmen() is True
    assert (tmp_path / "brickwart.db").exists() and not (tmp_path / f"{alt}.db").exists() and not (tmp_path / f"{alt}.db-wal").exists()
    assert sq.connect(tmp_path / "brickwart.db").execute("SELECT x FROM probe").fetchone() == (42,)
    assert db.uebernehmen() is False                                        # zweiter Start: nichts mehr zu tun
    (tmp_path / f"{alt}.db").write_bytes(b"x")                              # liegt beides da, bleibt die neue Datei unangetastet
    assert db.uebernehmen() is False and (tmp_path / f"{alt}.db").read_bytes() == b"x"
    monkeypatch.undo()
    # alte Sicherungen bleiben sichtbar, herunterladbar und zählen bei der Aufbewahrung mit
    backup.DIR.mkdir(parents=True, exist_ok=True)
    for p in backup.DIR.glob("brick*"):
        p.unlink()
    for name in (f"{alt}-2020-01-01.db.gz", f"{alt}-2020-01-02-vor-umstellung.db.gz", "brickwart-2020-01-03.db.gz", "brickfremd-2020-01-04.db.gz"):
        (backup.DIR / name).write_bytes(gzip.compress(b"x"))
    assert [f["name"] for f in backup.files()] == ["brickwart-2020-01-03.db.gz", f"{alt}-2020-01-02-vor-umstellung.db.gz", f"{alt}-2020-01-01.db.gz"]
    assert [f["datum"] for f in backup.files()] == ["2020-01-03", "2020-01-02", "2020-01-01"]
    assert client.get(f"/verwaltung/sicherung/{alt}-2020-01-01.db.gz").status_code == 200
    assert client.get("/verwaltung/sicherung/brickfremd-2020-01-04.db.gz").status_code == 404
    monkeypatch.setattr(backup, "KEEP", 2)
    neu = backup.run()
    assert neu.startswith("brickwart-") and not (backup.DIR / f"{alt}-2020-01-01.db.gz").exists()   # die älteste fällt weg, egal unter welchem Namen
    assert (backup.DIR / "brickfremd-2020-01-04.db.gz").exists()                                     # fremde Dateien werden nie gelöscht
    for p in backup.DIR.glob("brick*"):
        p.unlink()
