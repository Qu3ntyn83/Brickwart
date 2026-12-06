"""Testumgebung ohne Netz: eigener Datenordner, Mini-Katalog, Mini-BrickTracker-Datenbank."""
import gzip
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

TMP = Path(tempfile.mkdtemp(prefix="brickvault-test-"))
os.environ.update(DATA_DIR=str(TMP / "data"), CATALOG_AUTO="0", UMSTELLUNG_AUTO="0", BACKUP_AUTO="0", PRICE_AUTO="0", OFFER_AUTO="0", OFFER_PAUSE_SECONDS="0", RETIRED_URL="", APP_PASSWORD="",
                  BL_PAUSE_SECONDS="0")
for k in ("BL_CONSUMER_KEY", "BL_CONSUMER_SECRET", "BL_TOKEN_VALUE", "BL_TOKEN_SECRET", "ALBUM_URL", "ALBUM_PUBLIC_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

CATALOG = {
    "themes": "id,name,parent_id\n1,Star Wars,\n2,City,\n",
    "colors": "id,name,rgb,is_trans,num_parts,num_sets,y1,y2\n0,Black,05131D,False,1,1,2000,2000\n4,Red,C91A09,False,1,1,2000,2000\n",
    "parts": "part_num,name,part_cat_id,part_material\n3001,Brick 2 x 4,11,Plastic\n3626,Minifig Head,59,Plastic\n970,Minifig Legs,61,Plastic\n",
    "sets": ("set_num,name,year,theme_id,num_parts,img_url\n1000-1,Testschiff,2020,1,6,https://cdn.rebrickable.com/media/sets/1000-1.jpg\n"
             "2000-1,Zweitset,2010,2,10,\n3000-1,Ohne Inventar,2015,2,5,\n4000-1,\"Wunsch, mit Komma\",2024,1,3,\n9000-3,Sammelfigur Drei,2023,2,2,\n"),
    "minifigs": "fig_num,name,num_parts,img_url\nfig-000001,Testpilot,2,https://cdn.rebrickable.com/media/sets/fig-000001.jpg\n",
    "inventories": "id,version,set_num\n1,1,1000-1\n2,1,2000-1\n3,1,fig-000001\n4,1,4000-1\n5,2,1000-1\n6,1,9000-3\n",
    "inventory_parts": ("inventory_id,part_num,color_id,quantity,is_spare,img_url\n"
                        "1,3001,0,99,False,\n"                       # veraltete Version 1 von 1000-1: darf nicht benutzt werden
                        "5,3001,0,4,False,https://cdn.rebrickable.com/media/parts/a.jpg\n5,3001,4,2,False,\n5,3001,4,1,True,\n"
                        "2,3001,0,10,False,\n3,3626,4,1,False,\n3,970,0,1,False,\n4,3001,4,3,False,\n"),
    "inventory_minifigs": "inventory_id,fig_num,quantity\n5,fig-000001,2\n6,fig-000001,1\n",
}

BT_SCHEMA = """
CREATE TABLE rebrickable_sets ("set" TEXT, number TEXT, version INT, name TEXT, year INT, theme_id INT, number_of_parts INT, image TEXT, url TEXT, last_modified TEXT);
CREATE TABLE rebrickable_minifigures (figure TEXT, number INT, name TEXT, image TEXT, number_of_parts INT);
CREATE TABLE rebrickable_parts (part TEXT, color_id INT, color_name TEXT, color_rgb TEXT, color_transparent INT, name TEXT, category INT, image TEXT, image_id TEXT, url TEXT, print TEXT, bricklink_color_id INT, bricklink_color_name TEXT, bricklink_part_num TEXT);
CREATE TABLE bricktracker_metadata_statuses (id TEXT, name TEXT, displayed_on_grid INT);
CREATE TABLE bricktracker_metadata_tags (id TEXT, name TEXT);
CREATE TABLE bricktracker_set_statuses (id TEXT, status_minifigures_collected INT, status_set_checked INT, status_abc INT);
CREATE TABLE bricktracker_set_tags (id TEXT, tag_t1 INT, tag_t2 INT);
CREATE TABLE bricktracker_sets (id TEXT, "set" TEXT, description TEXT, storage TEXT, purchase_date REAL, purchase_location TEXT, purchase_price REAL);
CREATE TABLE bricktracker_minifigures (id TEXT, figure TEXT, quantity INT);
CREATE TABLE bricktracker_parts (id TEXT, figure TEXT, part TEXT, color INT, spare INT, quantity INT, element INT, rebrickable_inventory INT, missing INT, damaged INT, checked INT);
CREATE TABLE bricktracker_wishes ("set" TEXT, name TEXT, year INT, theme_id INT, number_of_parts INT, image TEXT, url TEXT);
"""
A, B, C = "aaaaaaaa-0000-4000-8000-000000000001", "aaaaaaaa-0000-4000-8000-000000000002", "aaaaaaaa-0000-4000-8000-000000000003"


def make_bt(path):
    c = sqlite3.connect(path)
    c.executescript(BT_SCHEMA)
    c.executemany("INSERT INTO rebrickable_sets VALUES (?,?,?,?,?,?,?,?,?,?)", [
        ("1000-1", "1000", 1, "Testschiff", 2020, 1, 6, "https://cdn.rebrickable.com/media/sets/1000-1.jpg", "https://rebrickable.com/sets/1000-1/", ""),
        ("2000-1", "2000", 1, "Zweitset", 2010, 2, 10, None, None, "")])
    c.execute("INSERT INTO rebrickable_minifigures VALUES ('fig-000001', 1, 'Testpilot', NULL, 2)")
    c.executemany("INSERT INTO rebrickable_parts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        ("3001", 0, "Black", "05131D", 0, "Brick 2 x 4", 11, None, None, "https://rebrickable.com/parts/3001/", None, 11, "Black", "3001"),
        ("3001", 4, "Red", "C91A09", 0, "Brick 2 x 4", 11, None, None, None, None, 5, "Red", "3001"),
        ("3626", 4, "Red", "C91A09", 0, "Minifig Head", 59, None, None, None, None, 5, "Red", "3626"),
        ("970", 0, "Black", "05131D", 0, "Minifig Legs", 61, None, None, None, None, None, None, None)])
    c.executemany("INSERT INTO bricktracker_metadata_statuses VALUES (?,?,1)", [
        ("minifigures_collected", "Minifiguren komplett"), ("set_checked", "Set komplett"), ("abc", "Anleitung vorhanden")])
    c.executemany("INSERT INTO bricktracker_metadata_tags VALUES (?,?)", [("t1", "#1"), ("t2", "Kiste A")])
    c.executemany("INSERT INTO bricktracker_sets VALUES (?,?,?,?,?,?,?)", [
        (A, "1000-1", None, None, None, None, None), (B, "1000-1", "zweites Exemplar", None, 1700000000.0, "Flohmarkt", 12.5), (C, "2000-1", None, None, None, None, None)])
    c.executemany("INSERT INTO bricktracker_set_statuses VALUES (?,?,?,?)", [(A, 1, 1, 1), (B, 0, 1, 0)])
    c.executemany("INSERT INTO bricktracker_set_tags VALUES (?,?,?)", [(A, 1, 0), (C, 1, 1)])
    c.executemany("INSERT INTO bricktracker_minifigures VALUES (?,?,?)", [(A, "fig-000001", 2)])
    parts = [  # id, figure, part, color, spare, qty, element, inv, missing, damaged, checked
        (A, None, "3001", 0, 0, 4, 300126, 1, 0, 0, 0), (A, None, "3001", 4, 0, 2, 300121, 1, 0, 1, 0), (A, None, "3001", 4, 1, 1, None, 1, 0, 0, 0),
        (A, "fig-000001", "3626", 4, 0, 1, None, 3, 0, 0, 0), (A, "fig-000001", "970", 0, 0, 1, None, 3, 0, 0, 0),
        (B, None, "3001", 0, 0, 4, None, 1, 2, 0, 0), (B, None, "3001", 4, 0, 2, None, 1, 0, 0, 0),
        (B, "fig-000001", "3626", 4, 0, 1, None, 3, 0, 0, 0),          # Figurenteil ohne Figureneintrag
        (C, None, "3001", 0, 0, 10, None, 2, 0, 0, 0)]
    c.executemany("INSERT INTO bricktracker_parts VALUES (?,?,?,?,?,?,?,?,?,?,?)", parts)
    c.execute("INSERT INTO bricktracker_wishes VALUES ('4000-1', 'Wunsch, mit Komma', 2024, 1, 3, NULL, NULL)")
    c.commit()
    c.execute("PRAGMA journal_mode = WAL")      # wie die echten BrickTracker-Kopien
    c.close()
    for extra in ("-wal", "-shm"):
        Path(str(path) + extra).unlink(missing_ok=True)


@pytest.fixture(scope="session")
def env():
    from app import catalog, db, importer
    db.init_schema()
    src = TMP / "catalog"
    src.mkdir()
    for name, text in CATALOG.items():
        with gzip.open(src / f"{name}.csv.gz", "wt", encoding="utf-8") as f:
            f.write(text)
    catalog.load(src)
    ro = TMP / "import"
    ro.mkdir()
    make_bt(ro / "Sammlung.db")
    os.chmod(ro / "Sammlung.db", 0o444)
    os.chmod(ro, 0o555)                           # nur lesbarer Ordner, wie der :ro-Mount im Container
    reports = importer.run({"home": None, "konvolut": None, "sammlung": str(ro / "Sammlung.db")})
    return {"reports": reports, "import_path": str(ro / "Sammlung.db"), "A": A, "B": B, "C": C}


@pytest.fixture(scope="session")
def client(env):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture()
def q():
    """Direkter Lesezugriff auf die Testdatenbank: q(sql, *args) -> Liste von dicts."""
    from app import db

    def run(sql, *args):
        with db.conn() as c:
            return c.execute(sql, args).fetchall()
    return run


@pytest.fixture()
def neu(client, q):
    """Frisches Set 1000-1 in der Sammlung 'home' anlegen; gibt die ID zurück."""
    def make(set_num="1000", coll="home", **extra):
        cid = q("SELECT id FROM collections WHERE slug = %s", coll)[0]["id"]
        r = client.post("/sets/anlegen", data={"art": "lego", "set_num": set_num, "collection_id": cid, **extra})
        assert r.status_code == 303, r.text
        return r.headers["location"].rsplit("/", 1)[-1]
    return make
