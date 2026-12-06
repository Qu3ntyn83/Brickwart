"""BrickVault – eine App für alle LEGO-Sammlungen (Home/Verkauf, Konvolut, Sammlung)."""
import csv
import datetime as dt
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse
from xml.sax.saxutils import escape

import httpx
from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import angebote, album, backup, catalog, db, felder, history, prices

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
HERE = Path(__file__).parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
PASSWORD = os.environ.get("APP_PASSWORD", "")
GUESTS_READ = os.environ.get("GUESTS_READ", "1") == "1"       # Gäste dürfen ohne Anmeldung lesen
NUR_ANGEMELDET = ("/verwaltung", "/verlauf", "/sets/neu")       # Seiten, die auch lesend nur nach Anmeldung erreichbar sind
IMG_HOSTS = {"cdn.rebrickable.com"}
PAGE = 60
STATE_LABEL = {"komplett": "komplett", "unvollstaendig": "unvollständig", "offen": "ungeprüft"}


def _secret():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    f = DATA_DIR / "secret.key"
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not f.exists():
            f.write_text(secrets.token_hex(32))
        return f.read_text().strip()
    except OSError:
        return secrets.token_hex(32)


@asynccontextmanager
async def lifespan(app):
    db.init_schema()
    with db.conn() as c:
        felder.seed(c)
    if os.environ.get("UMSTELLUNG_AUTO", "1") == "1":
        felder.umstellung_auto()         # alte Klick-Status und Tags aus dem Import werden ohne Zutun zu Feldwerten
    if os.environ.get("CATALOG_AUTO", "1") == "1":
        threading.Thread(target=catalog.scheduler, daemon=True, name="catalog").start()
    if os.environ.get("BACKUP_AUTO", "1") == "1":
        threading.Thread(target=backup.scheduler, daemon=True, name="backup").start()
    if os.environ.get("PRICE_AUTO", "1") == "1":
        threading.Thread(target=prices.scheduler, daemon=True, name="prices").start()
    if os.environ.get("OFFER_AUTO", "1") == "1":
        threading.Thread(target=angebote.scheduler, daemon=True, name="angebote").start()
    yield
    db.close()


app = FastAPI(title="BrickVault", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
T = Jinja2Templates(directory=HERE / "templates")


@app.middleware("http")
async def auth(request: Request, call_next):
    """Mit Passwort: Gäste dürfen lesen, ändern und verwalten nur nach Anmeldung (GUESTS_READ=0: alles nur nach Anmeldung).
    Ohne Passwort ist alles offen. Zusätzlich werden Änderungen von fremden Webseiten immer abgewiesen."""
    p, lesend = request.url.path, request.method in ("GET", "HEAD", "OPTIONS")
    if not lesend:
        # Schutz vor untergeschobenen Anfragen: ein Formular auf einer fremden Seite schickt deren Adresse als Origin mit
        origin = request.headers.get("origin")
        if origin and origin != "null" and urlparse(origin).netloc != request.headers.get("host", ""):
            return PlainTextResponse("Anfrage von fremder Seite abgewiesen.", status_code=403)
    frei = p.startswith("/static/") or p in ("/login", "/logout", "/healthz")
    if PASSWORD and not frei and not request.session.get("ok"):
        if not (GUESTS_READ and lesend and not p.startswith(NUR_ANGEMELDET)):
            if p.startswith("/api/") or not lesend:
                return JSONResponse({"error": "nicht angemeldet"}, status_code=401) if p.startswith("/api/") else RedirectResponse("/login", status_code=303)
            return RedirectResponse("/login?weiter=" + quote(p + ("?" + request.url.query if request.url.query else ""), safe=""), status_code=303)
    return await call_next(request)

# Session-Middleware zuletzt hinzufügen, damit sie außen um die Anmeldeprüfung liegt
app.add_middleware(SessionMiddleware, secret_key=_secret(), max_age=60 * 60 * 24 * 30, same_site="lax",
                   https_only=os.environ.get("COOKIE_SECURE", "0") == "1")


# ---------------------------------------------------------------- Hilfen
def img(url):
    if not url:
        return "/static/leer.svg"
    if urlparse(url).hostname in IMG_HOSTS:
        return "/img?u=" + quote(url, safe="")
    return url


def instructions_url(m):
    """Bauanleitung bei LEGO – nur für echte LEGO-Sets."""
    if m.get("is_custom") or (m.get("brand") or "LEGO") != "LEGO":
        return None
    return f"https://www.lego.com/de-de/service/building-instructions/{quote(str(m['number']))}"


def bricklink_part(p):
    if p.get("bl_part") and p.get("bl_color_id") is not None:
        return f"https://www.bricklink.com/v2/catalog/catalogitem.page?P={quote(p['bl_part'])}&idColor={p['bl_color_id']}"
    return None


def qs(request: Request, **changes):
    params = dict(request.query_params)
    for k, v in changes.items():
        if v in (None, ""):
            params.pop(k, None)
        else:
            params[k] = v
    return "?" + urlencode(params) if params else "?"


T.env.globals.update(img=img, instructions_url=instructions_url, bricklink_part=bricklink_part, qs=qs,
                     STATE_LABEL=STATE_LABEL, auth_on=bool(PASSWORD))
T.env.globals.update(feldwert=felder.anzeige)
T.env.filters["eur"] = lambda v: "" if v is None else f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")
T.env.filters["datum"] = lambda v: "" if not v else ".".join(reversed(str(v)[:10].split("-")))
T.env.filters["zahl"] = lambda v: f"{int(v or 0):,}".replace(",", ".")


def collections(c):
    return c.execute("SELECT * FROM collections ORDER BY sort, id").fetchall()


async def formular(request: Request):
    """Alle Formularfelder als dict – für Felder mit frei definierten Namen (feld_<id>)."""
    return dict(await request.form())


def darf(request):
    """Darf dieser Besucher ändern? Ohne Passwort jeder, mit Passwort nur Angemeldete."""
    return not PASSWORD or bool(request.session.get("ok"))


def page(request, name, **ctx):
    with db.conn() as c:
        ctx.setdefault("collections", collections(c))
        ctx["wish_count"] = c.execute("SELECT count(*) AS n FROM wishes").fetchone()["n"]
    ctx["flash"] = request.session.pop("flash", None)
    ctx["darf"] = darf(request)
    ctx["auth_on"] = bool(PASSWORD)
    ctx["ansicht"] = "tabelle" if request.cookies.get("ansicht") == "tabelle" else "raster"
    ctx["teileansicht"] = "tabelle" if request.cookies.get("teileansicht") == "tabelle" else "raster"
    return T.TemplateResponse(request, name, ctx)


def flash(request, text, kind="ok", undo=None, link=None):
    """link: (Adresse, Beschriftung) für einen Verweis hinter der Meldung."""
    request.session["flash"] = {"text": text, "kind": kind, "undo": undo, "link": list(link) if link else None}


def back(request, default="/"):
    ref = request.headers.get("referer", "")
    u = urlparse(ref)
    target = (u.path + ("?" + u.query if u.query else "")) if u.path.startswith("/") and u.netloc == request.url.netloc else default
    return RedirectResponse(target, status_code=303)


def _uuid(v):
    try:
        return str(uuid.UUID(v))
    except ValueError:
        raise HTTPException(404)


def _num(v, typ=float):
    try:
        return typ(str(v).replace(",", ".")) if v not in (None, "") else None
    except ValueError:
        return None


# ---------------------------------------------------------------- Anmeldung
@app.get("/healthz")
def healthz():
    with db.conn() as c:
        c.execute("SELECT 1")
    return {"ok": True}


def _weiter(v):
    """Ziel nach der Anmeldung: nur Pfade dieser App, keine fremden Adressen."""
    return v if v.startswith("/") and not v.startswith("//") and "\\" not in v else "/"


@app.get("/login")
def login_form(request: Request, weiter: str = "/"):
    if not PASSWORD or request.session.get("ok"):
        return RedirectResponse(_weiter(weiter), status_code=303)
    return T.TemplateResponse(request, "login.html", {"error": False, "weiter": _weiter(weiter), "darf": False, "auth_on": False, "gaeste": GUESTS_READ})


@app.post("/login")
def login(request: Request, password: str = Form(""), weiter: str = Form("/")):
    if PASSWORD and hmac.compare_digest(password.encode(), PASSWORD.encode()):
        request.session["ok"] = True
        return RedirectResponse(_weiter(weiter), status_code=303)
    time.sleep(1.5)  # bremst Rateversuche
    return T.TemplateResponse(request, "login.html", {"error": True, "weiter": _weiter(weiter), "darf": False, "auth_on": False, "gaeste": GUESTS_READ}, status_code=401)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/" if GUESTS_READ or not PASSWORD else "/login", status_code=303)


# ---------------------------------------------------------------- Bilder (Cache auf Platte)
@app.get("/img")
def image(u: str):
    if urlparse(u).scheme != "https" or urlparse(u).hostname not in IMG_HOSTS:
        raise HTTPException(400)
    ext = os.path.splitext(urlparse(u).path)[1].lower()
    ext = ext if ext in (".jpg", ".jpeg", ".png", ".webp", ".gif") else ".jpg"
    f = DATA_DIR / "img" / (hashlib.sha1(u.encode()).hexdigest() + ext)
    if not f.exists():
        try:
            r = httpx.get(u, timeout=20, headers=catalog.UA, follow_redirects=True)
            r.raise_for_status()
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(f".{secrets.token_hex(4)}.tmp")
            tmp.write_bytes(r.content)
            tmp.replace(f)
        except Exception:
            return RedirectResponse("/static/leer.svg", status_code=302)
    return FileResponse(f, headers={"Cache-Control": "public, max-age=2592000, immutable"})


# ---------------------------------------------------------------- eigene Bilder (Fremdsets)
BILD_TYPEN = {b"\xff\xd8\xff": ".jpg", b"\x89PNG\r\n\x1a\n": ".png", b"GIF87a": ".gif", b"GIF89a": ".gif"}
BILD_MAX = 8 * 1024 * 1024


def _save_upload(datei: UploadFile | None):
    """Hochgeladenes Bild prüfen (Typ am Dateianfang, Größe) und ablegen. Gibt die Adresse zurück oder None."""
    if datei is None or not datei.filename:
        return None
    data = datei.file.read(BILD_MAX + 1)
    if len(data) > BILD_MAX:
        raise HTTPException(400, "Das Bild ist größer als 8 MB.")
    ext = next((e for sig, e in BILD_TYPEN.items() if data.startswith(sig)), None)
    if ext is None and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = ".webp"
    if ext is None:
        raise HTTPException(400, "Nur JPG, PNG, WebP oder GIF.")
    name = hashlib.sha1(data).hexdigest()[:20] + ext
    ziel = DATA_DIR / "uploads"
    ziel.mkdir(parents=True, exist_ok=True)
    (ziel / name).write_bytes(data)
    return f"/upload/{name}"


@app.get("/upload/{name}")
def upload(name: str):
    if not re.fullmatch(r"[0-9a-f]{20}\.(jpg|png|gif|webp)", name):
        raise HTTPException(404)
    f = DATA_DIR / "uploads" / name
    if not f.exists():
        raise HTTPException(404)
    return FileResponse(f, headers={"Cache-Control": "public, max-age=2592000, immutable"})


# ---------------------------------------------------------------- Sets
# Sortierschlüssel -> (ORDER-BY-Ausdruck mit {d} für die Richtung, Standardrichtung)
SORTS = {
    "nummer": ("(CAST(m.number AS INTEGER) = 0), CAST(m.number AS INTEGER) {d}, m.number {d}", "auf"),
    "name": ("m.name COLLATE NOCASE {d}", "auf"),
    "thema": ("(m.theme_name IS NULL), m.theme_name COLLATE NOCASE {d}", "auf"),
    "jahr": ("(m.year IS NULL), m.year {d}", "ab"),
    "teile": ("(m.num_parts IS NULL), m.num_parts {d}", "ab"),
    "sammlung": ("col.sort {d}", "auf"),
    "zustand": ("CASE s.state WHEN 'unvollstaendig' THEN 0 WHEN 'offen' THEN 1 ELSE 2 END {d}, s.missing DESC", "auf"),
    "figuren": ("s.figs {d}", "ab"),
    "tags": ("(tags IS NULL), tags COLLATE NOCASE {d}", "auf"),
    "fehlteile": ("s.missing {d}", "ab"),
    "neu": ("o.created_at {d}", "ab"),
    "wert": ("(pr.used_sold IS NULL), pr.used_sold {d}", "ab"),
}


def _richtung(sort, richtung, table, default):
    """Gültigen Sortierschlüssel und Richtung bestimmen: ('key', 'auf'|'ab')."""
    key = sort if sort in table else default
    std = table[key][1] if isinstance(table[key], tuple) else table[key]
    return key, richtung if richtung in ("auf", "ab") else std


def _pysort(rows, key, richtung, getters):
    """Liste sortieren; leere Werte stehen immer am Ende."""
    get = getters[key][0]
    voll = [r for r in rows if get(r) not in (None, "")]
    leer = [r for r in rows if get(r) in (None, "")]
    voll.sort(key=lambda r: (get(r).lower() if isinstance(get(r), str) else get(r)), reverse=richtung == "ab")
    return voll + leer


@app.get("/")
def sets(request: Request, c: str = "alle", q: str = "", thema: str = "", zustand: str = "",
         tag: str = "", jahr: str = "", sort: str = "nummer", richtung: str = "", seite: int = 1):
    with db.conn() as cn:
        fs = felder.alle(cn, gast=not darf(request))
    spalten = [f for f in fs if f["in_table"]]
    # Sortieren nach einem Feld: Schlüssel feld<id>
    sorts, join, join_args = dict(SORTS), "", []
    for f in spalten:
        ausdruck = {"auswahl": "(so.sort IS NULL), so.sort {d}, so.id {d}", "text": "(sv.text IS NULL), sv.text COLLATE NOCASE {d}"}.get(f["type"], "(sv.num IS NULL), sv.num {d}")
        sorts[f"feld{f['id']}"] = (ausdruck, "auf")
    sort, richtung = _richtung(sort, richtung, sorts, "nummer")
    if sort.startswith("feld"):
        join, join_args = " LEFT JOIN field_values sv ON sv.owned_set_id = o.id AND sv.field_id = %s LEFT JOIN field_options so ON so.id = sv.option_id", [int(sort[4:])]
    where, args = ["1=1"], []
    if c != "alle":
        where.append("col.slug = %s"); args.append(c)
    if q.strip():
        # Notizen durchsucht nur, wer sie auch sehen darf
        where.append("(m.set_num LIKE %s OR m.name LIKE %s" + (" OR o.description LIKE %s)" if darf(request) else ")"))
        args += [q.strip() + "%", f"%{q.strip()}%"] + ([f"%{q.strip()}%"] if darf(request) else [])
    if thema:
        where.append("m.theme_name = %s"); args.append(thema)
    if jahr.isdigit():
        where.append("m.year = %s"); args.append(int(jahr))
    if zustand in STATE_LABEL:
        where.append("s.state = %s"); args.append(zustand)
    elif zustand == "figuren":
        where.append("s.figs_incomplete > 0")
    elif zustand == "fremd":
        where.append("(m.is_custom = 1 OR m.brand <> 'LEGO')")
    # Filter je Feld: f<id>=<Wert-ID> | <Zahl> | 1 (Häkchen) | leer
    ff = {}
    for f in spalten + [x for x in fs if x["type"] == "haken" and not x["in_table"]]:
        v = request.query_params.get(f"f{f['id']}", "").strip()
        if not v:
            continue
        ex = "EXISTS (SELECT 1 FROM field_values x WHERE x.owned_set_id = o.id AND x.field_id = %s"
        if v == "leer":
            where.append("NOT " + ex + ")"); args.append(f["id"])
        elif f["type"] == "auswahl" and v.isdigit():
            where.append(ex + " AND x.option_id = %s)"); args += [f["id"], int(v)]
        elif f["type"] == "haken":
            where.append(ex + " AND x.num = 1)"); args.append(f["id"])
        elif f["type"] == "zahl" and _num(v) is not None:
            where.append(ex + " AND x.num = %s)"); args += [f["id"], _num(v)]
        elif f["type"] == "text":
            where.append(ex + " AND x.text LIKE %s)"); args += [f["id"], f"%{v}%"]
        else:
            continue
        ff[f["id"]] = v
    if tag.isdigit():
        where.append("EXISTS (SELECT 1 FROM set_tags x WHERE x.owned_set_id = o.id AND x.tag_id = %s)"); args.append(int(tag))
    base = ("FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num JOIN collections col ON col.id = o.collection_id "
            "JOIN v_set_state s ON s.id = o.id LEFT JOIN set_prices pr ON pr.set_num = o.set_num" + join + " WHERE " + " AND ".join(where))
    args = join_args + args
    seite = max(1, seite)
    with db.conn() as cn:
        total = cn.execute("SELECT count(*) AS n, coalesce(sum(m.num_parts),0) AS teile " + base, args).fetchone()
        rows = cn.execute(
            "SELECT o.id, o.set_num, o.description, m.number, m.name, m.year, m.theme_name, m.num_parts, m.image, m.brand, m.is_custom, "
            "col.slug AS coll_slug, col.name AS coll_name, s.state, s.missing, s.damaged, s.figs, s.figs_incomplete, pr.used_sold AS wert, "
            "(SELECT group_concat(name, ', ') FROM (SELECT t.name FROM set_tags st JOIN tags t ON t.id = st.tag_id WHERE st.owned_set_id = o.id ORDER BY t.name)) AS tags "
            + base + f" ORDER BY {sorts[sort][0].format(d='DESC' if richtung == 'ab' else 'ASC')}, m.set_num LIMIT %s OFFSET %s", args + [PAGE, (seite - 1) * PAGE]).fetchall()
        stats = cn.execute(
            "SELECT col.slug, count(o.id) AS sets, coalesce(sum(s.missing),0) AS missing, "
            "count(*) FILTER (WHERE s.state = 'komplett') AS komplett, count(*) FILTER (WHERE s.state = 'unvollstaendig') AS unvollstaendig "
            "FROM collections col LEFT JOIN owned_sets o ON o.collection_id = col.id LEFT JOIN v_set_state s ON s.id = o.id GROUP BY col.slug").fetchall()
        themes = [r["theme_name"] for r in cn.execute(
            "SELECT DISTINCT m.theme_name FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num WHERE m.theme_name IS NOT NULL ORDER BY 1")]
        tags = cn.execute("SELECT * FROM tags ORDER BY name").fetchall()
        fw = felder.werte(cn, [r["id"] for r in rows])
        # Auswahlliste für Zahlenfelder mit eigener Spalte: die tatsächlich vorkommenden Werte
        zahlen = {f["id"]: [int(r["num"]) if float(r["num"]).is_integer() else r["num"] for r in cn.execute(
            "SELECT DISTINCT num FROM field_values WHERE field_id = %s AND num IS NOT NULL ORDER BY num", (f["id"],))] for f in spalten if f["type"] == "zahl"}
        hat_werte = cn.execute("SELECT 1 FROM set_prices WHERE used_sold IS NOT NULL LIMIT 1").fetchone() is not None
    stats = {r["slug"]: r for r in stats}
    alle = {k: sum(r[k] for r in stats.values()) for k in ("sets", "missing", "komplett", "unvollstaendig")}
    ex = next((f for f in fs if f["system"] == "exemplar"), None) if darf(request) else None
    return page(request, "sets.html", rows=rows, total=total, hat_werte=hat_werte, stats=stats, alle=alle, themes=themes, tags=tags,
                felder=fs, spalten=spalten, fw=fw, ff=ff, zahlen=zahlen, ex_id=ex["id"] if ex else None,
                f=dict(c=c, q=q, thema=thema, zustand=zustand, tag=tag, jahr=jahr if jahr.isdigit() else '', sort=sort, richtung=richtung), seite=seite, std={k: v[1] for k, v in sorts.items()},
                seiten=max(1, -(-total["n"] // PAGE)))


@app.post("/sets/verschieben")
def sets_move(request: Request, ids: list[str] = Form(default=[]), collection_id: int = Form(...)):
    ids = [_uuid(i) for i in ids]
    if ids:
        with db.conn() as c:
            alt = {r["id"]: r["collection_id"] for r in c.execute(
                "SELECT id, collection_id FROM owned_sets WHERE id IN (SELECT value FROM json_each(%s)) AND collection_id <> %s", (db.ids(ids), collection_id))}
            n = c.execute("UPDATE owned_sets SET collection_id = %s WHERE id IN (SELECT value FROM json_each(%s))", (collection_id, db.ids(ids))).rowcount
            name = c.execute("SELECT name FROM collections WHERE id = %s", (collection_id,)).fetchone()["name"]
            uid = history.log(c, None, f"{len(alt)} Set(s) nach {name} verschoben", {"t": "move", "sets": alt}, label="Mehrere Sets") if alt else None
        flash(request, f"{n} Set(s) nach {name} verschoben.", undo=uid)
    else:
        flash(request, "Kein Set ausgewählt.", "warn")
    return back(request)


@app.post("/sets/aendern")
def sets_bulk_field(request: Request, ids: list[str] = Form(default=[]), feld: int = Form(...), form: dict = Depends(formular)):
    """Ein Feld für alle gewählten Sets auf einmal setzen."""
    ids = [_uuid(i) for i in ids]
    if not ids:
        flash(request, "Kein Set ausgewählt.", "warn")
        return back(request)
    with db.conn() as c:
        f = next((x for x in felder.alle(c) if x["id"] == feld), None)
        if not f:
            raise HTTPException(404)
        alt = {}
        try:
            for oid in ids:
                if c.execute("SELECT 1 FROM owned_sets WHERE id = %s", (oid,)).fetchone():
                    vorher, nachher = felder.setze(c, oid, f, form.get(f"wert_{feld}", ""))
                    if vorher != nachher:
                        alt[oid] = vorher
        except ValueError as e:
            c.rollback()
            flash(request, str(e), "warn")
            return back(request)
        uid = history.log(c, None, f"„{f['name']}“ bei {len(alt)} Set(s) geändert", {"t": "felder", "fid": f["id"], "sets": alt}, label="Mehrere Sets") if alt else None
    flash(request, f"„{f['name']}“ bei {len(alt)} von {len(ids)} Sets geändert.", undo=uid)
    return back(request)


@app.get("/sets/neu")
def set_new(request: Request, c: str = "sammlung"):
    with db.conn() as cn:
        tags = cn.execute("SELECT * FROM tags ORDER BY name").fetchall()
        fs = [f for f in felder.alle(cn) if f["system"] != "exemplar"]       # die Exemplar-Nummer vergibt die App
    serie = request.session.get("serie") or None                              # Vorgaben aus dem letzten Set, solange „mehrere nacheinander“ an ist
    return page(request, "set_new.html", vorwahl=c, katalog=catalog.info(), ziel="/sets/anlegen", wunsch=False, felder=fs, tags=tags, serie=serie)


def _labels(c, oid, form, tag_ids=()):
    """Felder aus dem Formular und Tags an ein neues Set hängen; unbekannte Tag-IDs werden übergangen."""
    felder.aus_formular(c, oid, form)
    c.execute("INSERT OR IGNORE INTO set_tags (owned_set_id, tag_id) SELECT %s, id FROM tags WHERE id IN (SELECT value FROM json_each(%s))",
              (oid, db.ids(tag_ids)))


@app.get("/api/katalog")
def api_catalog(q: str = ""):
    with db.conn() as c:
        rows = catalog.search(c, q)
        owned = {r["set_num"]: r["n"] for r in c.execute(
            "SELECT set_num, count(*) AS n FROM owned_sets WHERE set_num IN (SELECT value FROM json_each(%s)) GROUP BY 1", (db.ids(r["set_num"] for r in rows),))}
    return [{**r, "img": img(r["img_url"]), "owned": owned.get(r["set_num"], 0)} for r in rows]


def _custom_meta(c, brand, name, number, year, num_parts, image):
    if not name.strip():
        raise HTTPException(400, "Name fehlt")
    set_num = "X-" + uuid.uuid4().hex[:10]
    c.execute("INSERT INTO sets_meta (set_num, number, name, year, num_parts, image, brand, is_custom, theme_name) VALUES (%s,%s,%s,%s,%s,%s,%s,1,%s)",
              (set_num, number.strip() or "–", name.strip(), _num(year, int), _num(num_parts, int), image.strip() or None,
               brand.strip() or "Sonstige", brand.strip() or "Sonstige"))
    return set_num


@app.post("/sets/anlegen")
def set_add(request: Request, art: str = Form("lego"), set_num: str = Form(""), collection_id: int = Form(...), anzahl: int = Form(1),
            brand: str = Form(""), name: str = Form(""), number: str = Form(""), year: str = Form(""), num_parts: str = Form(""),
            image: str = Form(""), purchase_price: str = Form(""), purchase_date: str = Form(""), purchase_location: str = Form(""),
            tags: list[int] = Form(default=[]), bild: UploadFile | None = File(None), weiter: str = Form(""), form: dict = Depends(formular)):
    if weiter:                                                               # Sammlung, Felder, Tags, Kaufdatum und Händler gelten auch für das nächste Set
        vor = {k: v for k, v in form.items() if isinstance(v, str) and len(v) <= 200 and (k.startswith("feld_") or k in ("collection_id", "purchase_date", "purchase_location", "art", "brand"))}
        request.session["serie"] = {"n": (request.session.get("serie") or {}).get("n", 0), "vor": vor, "tags": tags[:50]}
    else:
        request.session.pop("serie", None)
    extra = dict(purchase_price=_num(purchase_price), purchase_date=purchase_date or None, purchase_location=purchase_location.strip() or None)
    with db.conn() as c:
        if art == "fremd":
            sn = _custom_meta(c, brand, name, number, year, num_parts, _save_upload(bild) or image)
            oid = str(uuid.uuid4())
            c.execute("INSERT INTO owned_sets (id, set_num, collection_id, purchase_price, purchase_date, purchase_location) VALUES (%s,%s,%s,%s,%s,%s)",
                      (oid, sn, collection_id, extra["purchase_price"], extra["purchase_date"], extra["purchase_location"]))
            _labels(c, oid, form, tags)
            note = ""
        else:
            sn = set_num.strip()
            if sn and "-" not in sn:
                sn += "-1"
            try:
                for _ in range(max(1, min(anzahl, 20))):
                    oid, note = catalog.add_owned_set(c, sn, collection_id, **extra)
                    _labels(c, oid, form, tags)
                felder.exemplar_vergeben(c, sn)
            except ValueError as e:
                flash(request, f"{e}. Katalog unter Verwaltung aktualisieren oder als Fremdset anlegen.", "warn")
                return RedirectResponse("/sets/neu", status_code=303)
    if weiter:
        with db.conn() as c:
            m = c.execute("SELECT m.number, m.name FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num WHERE o.id = %s", (oid,)).fetchone()
        request.session["serie"] = {**request.session["serie"], "n": request.session["serie"]["n"] + 1}
        flash(request, f"{m['number']} {m['name']} angelegt. " + note, "warn" if note else "ok", link=(f"/sets/{oid}", "Ansehen"))
        return RedirectResponse("/sets/neu", status_code=303)
    flash(request, "Set angelegt. " + note, "warn" if note else "ok")
    return RedirectResponse(f"/sets/{oid}", status_code=303)


@app.get("/sets/{oid}")
def set_detail(request: Request, oid: str):
    oid = _uuid(oid)
    with db.conn() as c:
        s = c.execute(
            "SELECT o.*, m.number, m.name, m.year, m.theme_name, m.num_parts, m.image, m.url, m.brand, m.is_custom, col.name AS coll_name, col.slug AS coll_slug, "
            "st.state, st.missing, st.damaged, st.figs, st.figs_incomplete "
            "FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num JOIN collections col ON col.id = o.collection_id JOIN v_set_state st ON st.id = o.id "
            "WHERE o.id = %s", (oid,)).fetchone()
        if not s:
            raise HTTPException(404)
        figs = c.execute("SELECT f.*, fm.name, fm.image FROM v_fig_state f JOIN figs_meta fm ON fm.fig_num = f.fig_num WHERE f.owned_set_id = %s ORDER BY fm.name", (oid,)).fetchall()
        parts = c.execute(
            "SELECT p.*, pm.name, pm.color_name, pm.color_rgb, pm.image, pm.url, pm.bl_part, pm.bl_color_id, "
            "p.quantity * coalesce(f.quantity, 1) AS total "
            "FROM owned_parts p LEFT JOIN parts_meta pm ON pm.part_num = p.part_num AND pm.color_id = p.color_id "
            "LEFT JOIN owned_minifigs f ON f.owned_set_id = p.owned_set_id AND f.fig_num = p.fig_num "
            "WHERE p.owned_set_id = %s ORDER BY p.spare, pm.color_name, pm.name, p.id", (oid,)).fetchall()
        fs = felder.alle(c, gast=not darf(request))
        fw = felder.werte(c, [oid]).get(oid, {})
        tags = c.execute("SELECT t.*, EXISTS (SELECT 1 FROM set_tags x WHERE x.tag_id = t.id AND x.owned_set_id = %s) AS aktiv FROM tags t ORDER BY t.name", (oid,)).fetchall()
        copies = c.execute("SELECT o.id, col.name FROM owned_sets o JOIN collections col ON col.id = o.collection_id WHERE o.set_num = %s AND o.id <> %s", (s["set_num"], oid)).fetchall()
        verlauf = c.execute("SELECT id, at, text FROM changes WHERE owned_set_id = %s ORDER BY id DESC LIMIT 12", (oid,)).fetchall()
        preis = c.execute("SELECT * FROM set_prices WHERE set_num = %s", (s["set_num"],)).fetchone()
    fig_parts = {}
    for p in parts:
        if p["fig_num"]:
            fig_parts.setdefault(p["fig_num"], []).append(p)
    if not darf(request):          # Kaufdaten, Notizen und Verlauf sind nichts für Gäste
        s = {**s, "purchase_price": None, "purchase_date": None, "purchase_location": None, "description": None, "storage": None, "source": ""}
        verlauf = []
    return page(request, "set_detail.html", s=s, figs=figs, parts=[p for p in parts if not p["fig_num"]], fig_parts=fig_parts,
                felder=fs, fw=fw, tags=tags, copies=copies, verlauf=verlauf, preis=preis, preise_aktiv=prices.enabled())


@app.post("/sets/{oid}/bearbeiten")
def set_edit(request: Request, oid: str, collection_id: int = Form(...), description: str = Form(""), storage: str = Form(""),
             purchase_price: str = Form(""), purchase_date: str = Form(""), purchase_location: str = Form("")):
    oid = _uuid(oid)
    neu = dict(collection_id=collection_id, description=description.strip() or None, storage=storage.strip() or None, purchase_price=_num(purchase_price),
               purchase_date=_datum(purchase_date), purchase_location=purchase_location.strip() or None)
    with db.conn() as c:
        alt = c.execute("SELECT collection_id, description, storage, purchase_price, purchase_date, purchase_location FROM owned_sets WHERE id = %s", (oid,)).fetchone()
        if not alt:
            raise HTTPException(404)
        geaendert = {k: alt[k] for k in neu if alt[k] != neu[k]}
        uid = None
        if geaendert:
            c.execute("UPDATE owned_sets SET collection_id=%s, description=%s, storage=%s, purchase_price=%s, purchase_date=%s, purchase_location=%s WHERE id=%s", (*neu.values(), oid))
            namen = dict(collection_id="Sammlung", description="Notiz", storage="Lagerort", purchase_price="Kaufpreis", purchase_date="Kaufdatum", purchase_location="Gekauft bei")
            uid = history.log(c, oid, "Geändert: " + ", ".join(namen[k] for k in geaendert), {"t": "set", "fields": geaendert})
    flash(request, "Gespeichert." if geaendert else "Nichts geändert.", undo=uid)
    return RedirectResponse(f"/sets/{oid}", status_code=303)


@app.post("/sets/{oid}/loeschen")
def set_delete(request: Request, oid: str):
    oid = _uuid(oid)
    with db.conn() as c:
        meta = c.execute("SELECT m.* FROM sets_meta m JOIN owned_sets o ON o.set_num = m.set_num WHERE o.id = %s", (oid,)).fetchone()
        if not meta:
            raise HTTPException(404)
        label = history.set_label(c, oid)
        snap = history.snapshot(c, oid)
        c.execute("DELETE FROM owned_sets WHERE id = %s", (oid,))
        c.execute("DELETE FROM changes WHERE owned_set_id = %s", (oid,))      # ältere Einträge des Sets wären nach dem Löschen nicht mehr anwendbar
        uid = history.log(c, oid, f"{label} gelöscht", {"t": "delete", "snap": snap, "meta": meta}, label=label)
    flash(request, f"{label} gelöscht.", undo=uid)
    return RedirectResponse("/", status_code=303)


@app.post("/sets/{oid}/stammdaten")
def set_meta_edit(request: Request, oid: str, brand: str = Form(""), name: str = Form(""), number: str = Form(""), year: str = Form(""),
                  num_parts: str = Form(""), image: str = Form(""), bild: UploadFile | None = File(None)):
    """Name, Hersteller, Nummer und Bild eines Fremdsets ändern (LEGO-Sets kommen aus dem Katalog)."""
    oid = _uuid(oid)
    if not name.strip():
        flash(request, "Der Name darf nicht leer sein.", "warn")
        return RedirectResponse(f"/sets/{oid}", status_code=303)
    neu_bild = _save_upload(bild)
    with db.conn() as c:
        m = c.execute("SELECT m.set_num, m.is_custom, m.image FROM sets_meta m JOIN owned_sets o ON o.set_num = m.set_num WHERE o.id = %s", (oid,)).fetchone()
        if not m or not m["is_custom"]:
            raise HTTPException(404)
        c.execute("UPDATE sets_meta SET brand = %s, theme_name = %s, name = %s, number = %s, year = %s, num_parts = %s, image = %s WHERE set_num = %s",
                  (brand.strip() or "Sonstige", brand.strip() or "Sonstige", name.strip(), number.strip() or "–", _num(year, int), _num(num_parts, int),
                   neu_bild or image.strip() or None, m["set_num"]))
    flash(request, "Stammdaten gespeichert.")
    return RedirectResponse(f"/sets/{oid}", status_code=303)


@app.post("/sets/{oid}/inventar")
def set_reload_inventory(request: Request, oid: str):
    """Teile und Figuren neu aus dem Katalog laden; Fehl-/Defektmengen und Bestätigungen werden übernommen, wo das Teil noch vorkommt."""
    oid = _uuid(oid)
    with db.conn() as c:
        o = c.execute("SELECT o.set_num, m.is_custom FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num WHERE o.id = %s", (oid,)).fetchone()
        if not o or o["is_custom"]:
            raise HTTPException(404)
        if not c.execute("SELECT 1 FROM cat_inventories WHERE set_num = %s", (o["set_num"],)).fetchone():
            flash(request, "Zu diesem Set gibt es im Katalog kein Inventar. Katalog unter Verwaltung aktualisieren.", "warn")
            return RedirectResponse(f"/sets/{oid}", status_code=303)
        snap = history.snapshot(c, oid)
        c.execute("DELETE FROM owned_parts WHERE owned_set_id = %s", (oid,))
        c.execute("DELETE FROM owned_minifigs WHERE owned_set_id = %s", (oid,))
        catalog.fill_inventory(c, oid, o["set_num"])
        # Zustand übernehmen: gleiche Figur, gleiches Teil, gleiche Farbe, gleiche Art (Ersatzteil ja/nein)
        alt = {}
        for fig, part, color, spare, qty, _el, missing, damaged, checked in snap["parts"]:
            k = (fig, part, color, int(bool(spare)))
            a = alt.setdefault(k, [0, 0, 0])
            a[0] += missing; a[1] += damaged; a[2] = a[2] or int(bool(checked))
        verloren = 0
        for r in c.execute("SELECT p.id, p.fig_num, p.part_num, p.color_id, p.spare, p.quantity * coalesce(f.quantity, 1) AS total FROM owned_parts p "
                           "LEFT JOIN owned_minifigs f ON f.owned_set_id = p.owned_set_id AND f.fig_num = p.fig_num WHERE p.owned_set_id = %s", (oid,)).fetchall():
            a = alt.pop((r["fig_num"], r["part_num"], r["color_id"], int(bool(r["spare"]))), None)
            if a and any(a):
                c.execute("UPDATE owned_parts SET missing = %s, damaged = %s, checked = %s WHERE id = %s", (min(a[0], r["total"]), min(a[1], r["total"]), a[2], r["id"]))
        verloren = sum(1 for a in alt.values() if a[0] or a[1])
        c.executemany("UPDATE owned_minifigs SET confirmed = %s WHERE owned_set_id = %s AND fig_num = %s", [(f["confirmed"], oid, f["fig_num"]) for f in snap["figs"]])
        uid = history.log(c, oid, "Inventar neu aus dem Katalog geladen", {"t": "inventory", "snap": snap})
    flash(request, "Inventar neu geladen." + (f" {verloren} Fehl-/Defektangaben ließen sich nicht übernehmen, weil das Teil im Katalog nicht mehr vorkommt." if verloren else ""),
          "warn" if verloren else "ok", undo=uid)
    return RedirectResponse(f"/sets/{oid}", status_code=303)


@app.get("/verlauf")
def changes(request: Request, seite: int = 1):
    seite = max(1, seite)
    with db.conn() as c:
        n = c.execute("SELECT count(*) AS n FROM changes").fetchone()["n"]
        rows = c.execute("SELECT ch.id, ch.at, ch.owned_set_id, ch.label, ch.text, EXISTS (SELECT 1 FROM owned_sets o WHERE o.id = ch.owned_set_id) AS da "
                         "FROM changes ch ORDER BY ch.id DESC LIMIT %s OFFSET %s", (PAGE, (seite - 1) * PAGE)).fetchall()
    return page(request, "verlauf.html", rows=rows, n=n, seite=seite, seiten=max(1, -(-n // PAGE)), behalten=history.KEEP)


@app.post("/verlauf/{cid}/rueckgaengig")
def change_undo(request: Request, cid: int):
    try:
        with db.conn() as c:
            text, oid = history.undo(c, cid)
        flash(request, text)
    except ValueError as e:
        oid = None
        flash(request, f"Rückgängig nicht möglich: {e}", "warn")
    ref = urlparse(request.headers.get("referer", "")).path
    # nach dem Wiederherstellen eines gelöschten Sets direkt dorthin; sonst zurück, wo man war
    if oid and (ref in ("/", "") or ref.startswith("/sets/")):
        return RedirectResponse(f"/sets/{oid}", status_code=303)
    return back(request, "/verlauf")


def _states(c, oid):
    s = c.execute("SELECT state, missing, damaged, figs_incomplete FROM v_set_state WHERE id = %s", (oid,)).fetchone()
    figs = {str(r["id"]): {"state": r["state"], "missing": r["missing"]} for r in
            c.execute("SELECT id, state, missing FROM v_fig_state WHERE owned_set_id = %s", (oid,))}
    return {"set": s, "figs": figs, "labels": STATE_LABEL}


@app.post("/api/teile/{pid}")
def api_part(pid: int, data: dict = Body(...)):
    with db.conn() as c:
        p = c.execute("SELECT p.*, p.quantity * coalesce(f.quantity, 1) AS total FROM owned_parts p "
                      "LEFT JOIN owned_minifigs f ON f.owned_set_id = p.owned_set_id AND f.fig_num = p.fig_num WHERE p.id = %s", (pid,)).fetchone()
        if not p:
            raise HTTPException(404)
        missing = max(0, min(int(data.get("missing", p["missing"])), p["total"]))
        damaged = max(0, min(int(data.get("damaged", p["damaged"])), p["total"]))
        checked = bool(data.get("checked", p["checked"]))
        if (missing, damaged, checked) != (p["missing"], p["damaged"], bool(p["checked"])):
            teile = [f"fehlt {p['missing']} → {missing}"] * (missing != p["missing"]) + [f"defekt {p['damaged']} → {damaged}"] * (damaged != p["damaged"])
            # der "vorher"-Wert im Text bleibt bei zusammengefassten Klicks der allererste
            history.log_part(c, p, f"Teil {p['part_num']}: " + (", ".join(teile) or "geprüft geändert"))
        c.execute("UPDATE owned_parts SET missing=%s, damaged=%s, checked=%s WHERE id=%s", (missing, damaged, checked, pid))
        return {"missing": missing, "damaged": damaged, "checked": checked, **_states(c, p["owned_set_id"])}


@app.post("/api/figuren/{fid}")
def api_fig(fid: int, data: dict = Body(...)):
    """komplett: alle Teile da + bestätigt · fehlt: alle Teile fehlen · offen: Bestätigung zurücknehmen"""
    with db.conn() as c:
        f = c.execute("SELECT * FROM owned_minifigs WHERE id = %s", (fid,)).fetchone()
        if not f:
            raise HTTPException(404)
        a = data.get("aktion")
        key = (f["owned_set_id"], f["fig_num"])
        if a not in ("komplett", "fehlt", "offen"):
            raise HTTPException(400)
        vorher = {str(r["id"]): r["missing"] for r in c.execute("SELECT id, missing FROM owned_parts WHERE owned_set_id = %s AND fig_num = %s", key)}
        fname = c.execute("SELECT name FROM figs_meta WHERE fig_num = %s", (f["fig_num"],)).fetchone()["name"]
        history.log(c, f["owned_set_id"], f"Figur {fname}: " + {"komplett": "als komplett markiert", "fehlt": "als fehlend markiert", "offen": "Bestätigung zurückgenommen"}[a],
                    {"t": "fig", "fid": fid, "confirmed": f["confirmed"], "parts": vorher})
        if a == "komplett":
            c.execute("UPDATE owned_parts SET missing = 0 WHERE owned_set_id = %s AND fig_num = %s", key)
            c.execute("UPDATE owned_minifigs SET confirmed = 1 WHERE id = %s", (fid,))
        elif a == "fehlt":
            c.execute("UPDATE owned_parts SET missing = quantity * %s WHERE owned_set_id = %s AND fig_num = %s AND NOT spare", (f["quantity"], *key))
            c.execute("UPDATE owned_minifigs SET confirmed = 0 WHERE id = %s", (fid,))
        elif a == "offen":
            c.execute("UPDATE owned_minifigs SET confirmed = 0 WHERE id = %s", (fid,))
        else:
            raise HTTPException(400)
        parts = {str(r["id"]): r["missing"] for r in c.execute("SELECT id, missing FROM owned_parts WHERE owned_set_id = %s AND fig_num = %s", key)}
        return {"parts": parts, **_states(c, f["owned_set_id"])}


@app.post("/api/sets/{oid}")
def api_set(oid: str, data: dict = Body(...)):
    oid = _uuid(oid)
    with db.conn() as c:
        if data.get("art") == "tag":
            table, col = "set_tags", "tag_id"
            war = c.execute(f"SELECT 1 FROM {table} WHERE owned_set_id = %s AND {col} = %s", (oid, int(data["id"]))).fetchone() is not None
            if war != bool(data.get("an")):
                n = c.execute("SELECT name FROM tags WHERE id = %s", (int(data["id"]),)).fetchone()
                if n:
                    history.log(c, oid, f"Tag „{n['name']}“ {'gesetzt' if data.get('an') else 'entfernt'}",
                                {"t": "label", "art": data["art"], "lid": int(data["id"]), "an": war})
            if data.get("an"):
                c.execute(f"INSERT INTO {table} (owned_set_id, {col}) VALUES (%s,%s) ON CONFLICT DO NOTHING", (oid, int(data["id"])))
            else:
                c.execute(f"DELETE FROM {table} WHERE owned_set_id = %s AND {col} = %s", (oid, int(data["id"])))
        return _states(c, oid)


@app.post("/api/sets/{oid}/feld")
def api_field(oid: str, data: dict = Body(...)):
    """Einen Feldwert setzen. data: {feld: id, wert: ...}"""
    oid = _uuid(oid)
    with db.conn() as c:
        if not c.execute("SELECT 1 FROM owned_sets WHERE id = %s", (oid,)).fetchone():
            raise HTTPException(404)
        f = next((x for x in felder.alle(c) if x["id"] == data.get("feld")), None)
        if not f:
            raise HTTPException(404)
        try:
            alt, neu = felder.setze(c, oid, f, data.get("wert"))
        except ValueError as e:
            raise HTTPException(400, str(e))
        if alt != neu:
            zeige = lambda roh: felder.anzeige(f, roh and {**roh, "name": (c.execute("SELECT name FROM field_options WHERE id = %s", (roh["option_id"],)).fetchone() or {}).get("name") if roh.get("option_id") else None}) or "leer"
            history.log(c, oid, f"{f['name']}: {zeige(alt)} → {zeige(neu)}", {"t": "feld", "fid": f["id"], "alt": alt})
        v = felder.werte(c, [oid]).get(oid, {}).get(f["id"])
        return {"anzeige": felder.anzeige(f, v), **_states(c, oid)}


# ---------------------------------------------------------------- Minifiguren
def _fig_rows(c, slug):
    where, args = "", []
    if slug not in ("alle", "album"):
        where, args = "WHERE col.slug = %s", [slug]
    return c.execute(
        "SELECT f.fig_num, fm.name, fm.image, sum(f.quantity) AS qty, count(*) AS sets, "
        "count(*) FILTER (WHERE f.state = 'unvollstaendig') AS unvollstaendig, count(*) FILTER (WHERE f.state = 'komplett') AS komplett, "
        "coalesce(sum(f.missing),0) AS missing, replace(group_concat(DISTINCT col.name), ',', ', ') AS colls "
        "FROM v_fig_state f JOIN figs_meta fm ON fm.fig_num = f.fig_num JOIN owned_sets o ON o.id = f.owned_set_id "
        f"JOIN collections col ON col.id = o.collection_id {where} GROUP BY f.fig_num, fm.name, fm.image", args).fetchall()


FIG_SORTS = {"name": (lambda r: r["name"], "auf"), "nummer": (lambda r: r["fig_num"] or r.get("album_key"), "auf"),
             "stueck": (lambda r: r["gesamt"], "ab"), "sets": (lambda r: r["sets"], "ab"), "album": (lambda r: r["album"], "ab"),
             "zustand": (lambda r: r["missing"], "ab"), "sammlungen": (lambda r: r["colls"], "auf")}


@app.get("/minifiguren")
def minifigs(request: Request, c: str = "alle", q: str = "", filter: str = "", sort: str = "name", richtung: str = "", seite: int = 1):
    sort, richtung = _richtung(sort, richtung, FIG_SORTS, "name")
    with db.conn() as cn:
        rows = [] if c == "album" else [dict(r, album=0) for r in _fig_rows(cn, c)]
        alb = album.figures(cn) if c in ("alle", "album") else []
        counts = {r["slug"]: r for r in cn.execute(
            "SELECT col.slug, coalesce(sum(f.quantity),0) AS qty FROM collections col LEFT JOIN owned_sets o ON o.collection_id = col.id "
            "LEFT JOIN owned_minifigs f ON f.owned_set_id = o.id GROUP BY col.slug")}
    by = {r["fig_num"]: r for r in rows}
    for a in alb:  # Albumfiguren dazumischen: gleiche fig-ID zählt zusammen, sonst eigener Eintrag
        r = by.get(a["fig_num"]) if a["fig_num"] else None
        if r:
            r["album"] += a["qty"]
        else:
            r = dict(fig_num=a["fig_num"], name=a["name"], image=a["image"], qty=0, sets=0, unvollstaendig=0, komplett=0, missing=0,
                     colls="", album=a["qty"], album_key=a["key"])
            rows.append(r)
            if a["fig_num"]:
                by[a["fig_num"]] = r
    for r in rows:
        r["gesamt"] = r["qty"] + r["album"]
    if q.strip():
        n = q.strip().lower()
        rows = [r for r in rows if n in (r["name"] or "").lower() or n in (r["fig_num"] or "").lower()]
    if filter == "unvollstaendig":
        rows = [r for r in rows if r["unvollstaendig"]]
    elif filter == "mehrfach":
        rows = [r for r in rows if r["gesamt"] > 1]
    rows.sort(key=lambda r: ((r["name"] or "").lower(), r["fig_num"] or ""))
    rows = _pysort(rows, sort, richtung, FIG_SORTS)
    seite = max(1, seite)
    return page(request, "minifigs.html", rows=rows[(seite - 1) * PAGE: seite * PAGE], n=len(rows), stueck=sum(r["gesamt"] for r in rows),
                counts=counts, album=album.status(), f=dict(c=c, q=q, filter=filter, sort=sort, richtung=richtung),
                std={k: v[1] for k, v in FIG_SORTS.items()}, seite=seite, seiten=max(1, -(-len(rows) // PAGE)))


@app.get("/minifiguren/{fig_num}")
def minifig_detail(request: Request, fig_num: str):
    with db.conn() as c:
        fig = c.execute("SELECT * FROM figs_meta WHERE fig_num = %s", (fig_num,)).fetchone()
        if not fig:
            cat = c.execute("SELECT fig_num, name, img_url AS image, num_parts FROM cat_minifigs WHERE fig_num = %s", (fig_num,)).fetchone()
            if not cat:
                raise HTTPException(404)
            fig = cat
        owned = c.execute(
            "SELECT f.*, o.set_num, m.name AS set_name, m.number, col.name AS coll_name FROM v_fig_state f JOIN owned_sets o ON o.id = f.owned_set_id "
            "JOIN sets_meta m ON m.set_num = o.set_num JOIN collections col ON col.id = o.collection_id WHERE f.fig_num = %s ORDER BY col.sort, m.set_num", (fig_num,)).fetchall()
        parts = c.execute(
            "SELECT p.*, pm.name, pm.color_name, pm.color_rgb, pm.image, pm.url, pm.bl_part, pm.bl_color_id, p.quantity * f.quantity AS total "
            "FROM owned_parts p JOIN owned_minifigs f ON f.owned_set_id = p.owned_set_id AND f.fig_num = p.fig_num "
            "LEFT JOIN parts_meta pm ON pm.part_num = p.part_num AND pm.color_id = p.color_id WHERE p.fig_num = %s ORDER BY p.owned_set_id, pm.name, p.id", (fig_num,)).fetchall()
        alb = [a for a in album.figures(c) if a["fig_num"] == fig_num]
    by_set = {}
    for p in parts:
        by_set.setdefault(str(p["owned_set_id"]), []).append(p)
    return page(request, "minifig_detail.html", fig=fig, owned=owned, by_set=by_set, alb=alb, album=album.status())


# ---------------------------------------------------------------- Fehlteile
def _problems(c, slug):
    where, args = "(p.missing > 0 OR p.damaged > 0)", []
    if slug != "alle":
        where += " AND col.slug = %s"; args.append(slug)
    rows = c.execute(
        "SELECT p.part_num, p.color_id, pm.name, pm.color_name, pm.color_rgb, pm.image, pm.url, pm.bl_part, pm.bl_color_id, "
        "sum(p.missing) AS missing, sum(p.damaged) AS damaged, count(DISTINCT p.owned_set_id) AS sets, "
        "json_group_array(DISTINCT json_object('id', o.id, 'set_num', o.set_num)) AS in_sets "
        "FROM owned_parts p JOIN owned_sets o ON o.id = p.owned_set_id JOIN collections col ON col.id = o.collection_id "
        "LEFT JOIN parts_meta pm ON pm.part_num = p.part_num AND pm.color_id = p.color_id "
        f"WHERE {where} GROUP BY p.part_num, p.color_id, pm.name, pm.color_name, pm.color_rgb, pm.image, pm.url, pm.bl_part, pm.bl_color_id "
        "ORDER BY sum(p.missing) DESC, pm.name", args).fetchall()
    for r in rows:
        r["in_sets"] = json.loads(r["in_sets"])
    return rows


PART_SORTS = {"teil": (lambda r: r["part_num"], "auf"), "name": (lambda r: r["name"], "auf"), "farbe": (lambda r: r["color_name"], "auf"),
              "fehlt": (lambda r: r["missing"], "ab"), "defekt": (lambda r: r["damaged"], "ab"), "sets": (lambda r: r["sets"], "ab")}


def _donors(c, rows, quelle):
    """Für die gezeigten Fehlteile: in welchen Sets der gewählten Sammlung steckt dasselbe Teil in derselben Farbe und ist dort vorhanden?
    Sets, in denen das Teil selbst als fehlend markiert ist, zählen nicht als Spender."""
    if not rows or not quelle:
        return {}
    w, args = ("", []) if quelle == "alle" else ("AND col.slug = %s", [quelle])
    keys = db.ids(f"{r['part_num']}/{r['color_id']}" for r in rows)
    out = {}
    for r in c.execute(
            "SELECT p.part_num, p.color_id, o.id, o.set_num, col.name AS coll, "
            "sum(p.quantity * coalesce(f.quantity, 1) - p.missing - p.damaged) AS frei "
            "FROM owned_parts p JOIN owned_sets o ON o.id = p.owned_set_id JOIN collections col ON col.id = o.collection_id "
            "LEFT JOIN owned_minifigs f ON f.owned_set_id = p.owned_set_id AND f.fig_num = p.fig_num "
            f"WHERE (p.part_num || '/' || p.color_id) IN (SELECT value FROM json_each(%s)) {w} "
            "GROUP BY p.part_num, p.color_id, o.id HAVING sum(p.missing) = 0 AND frei > 0 ORDER BY frei DESC", [keys, *args]):
        out.setdefault((r["part_num"], r["color_id"]), []).append(r)
    return out


PART_SORTS = {"teil": (lambda r: r["part_num"], "auf"), "name": (lambda r: r["name"], "auf"), "farbe": (lambda r: r["color_name"], "auf"),
              "fehlt": (lambda r: r["missing"], "ab"), "defekt": (lambda r: r["damaged"], "ab"), "sets": (lambda r: r["sets"], "ab")}


@app.get("/fehlteile")
def problems(request: Request, c: str = "alle", quelle: str = "", nur: str = "", sort: str = "fehlt", richtung: str = "", seite: int = 1):
    sort, richtung = _richtung(sort, richtung, PART_SORTS, "fehlt")
    with db.conn() as cn:
        rows = _pysort(_problems(cn, c), sort, richtung, PART_SORTS)
        slugs = {x["slug"] for x in collections(cn)}
        quelle = quelle if quelle in slugs or quelle == "alle" else ""
        deckbar = None
        if quelle:
            # Spender für alle Fehlteile bestimmen (für Zählung und Filter), in Blöcken wegen der Parametergröße
            spender = {}
            for i in range(0, len(rows), 400):
                spender.update(_donors(cn, rows[i:i + 400], quelle))
            for r in rows:
                # das Set, dem das Teil fehlt, kann nicht sein eigener Spender sein
                eigene = {x["id"] for x in r["in_sets"]}
                r["spender"] = [d for d in spender.get((r["part_num"], r["color_id"]), []) if d["id"] not in eigene]
                r["frei"] = sum(d["frei"] for d in r["spender"])
            deckbar = dict(arten=sum(1 for r in rows if r["missing"] and r["frei"]), stueck=sum(min(r["missing"], r["frei"]) for r in rows))
            if nur == "deckbar":
                rows = [r for r in rows if r["frei"]]
    seite = max(1, seite)
    return page(request, "parts.html", rows=rows[(seite - 1) * PAGE: seite * PAGE], n=len(rows), missing=sum(r["missing"] for r in rows),
                damaged=sum(r["damaged"] for r in rows), f=dict(c=c, sort=sort, richtung=richtung, quelle=quelle, nur=nur),
                std={k: v[1] for k, v in PART_SORTS.items()}, deckbar=deckbar, seite=seite, seiten=max(1, -(-len(rows) // PAGE)))


@app.get("/fehlteile/export.csv")
def problems_csv(c: str = "alle"):
    with db.conn() as cn:
        rows = _problems(cn, c)
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Teil", "Farbe", "Farb-ID", "Name", "Fehlt", "Beschädigt", "BrickLink-Teil", "BrickLink-Farbe", "Sets"])
    for r in rows:
        w.writerow([r["part_num"], r["color_name"], r["color_id"], r["name"], r["missing"], r["damaged"], r["bl_part"] or "", r["bl_color_id"] if r["bl_color_id"] is not None else "",
                    " ".join(sorted({s["set_num"] for s in r["in_sets"]}))])
    return Response("﻿" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="fehlteile-{c}.csv"'})


@app.get("/fehlteile/bricklink.xml")
def problems_bricklink(c: str = "alle"):
    """BrickLink-Wanted-List (Upload unter Wanted > Upload). Teile ohne BrickLink-Zuordnung fehlen in der Datei."""
    with db.conn() as cn:
        rows = _problems(cn, c)
    items = [f"<ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>{escape(r['bl_part'])}</ITEMID><COLOR>{r['bl_color_id']}</COLOR><MINQTY>{r['missing']}</MINQTY></ITEM>"
             for r in rows if r["missing"] and r["bl_part"] and r["bl_color_id"] is not None]
    return Response("<INVENTORY>\n" + "\n".join(items) + "\n</INVENTORY>\n", media_type="application/xml",
                    headers={"Content-Disposition": f'attachment; filename="bricklink-wanted-{c}.xml"'})


# ---------------------------------------------------------------- Statistik
@app.get("/statistik")
def statistics(request: Request, c: str = "alle"):
    w, args = ("", []) if c == "alle" else ("WHERE col.slug = %s", [c])
    base = f"FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num JOIN collections col ON col.id = o.collection_id {w}"
    sets_in = f"SELECT o.id {base}"
    with db.conn() as cn:
        o = cn.execute(
            "SELECT count(*) AS sets, count(DISTINCT o.set_num) AS unique_sets, coalesce(sum(m.num_parts),0) AS katalog_teile, "
            "sum(m.is_custom = 1 OR m.brand <> 'LEGO') AS fremd, "
            "count(o.purchase_price) AS mit_preis, coalesce(sum(o.purchase_price),0) AS summe, avg(o.purchase_price) AS schnitt, "
            "min(o.purchase_price) AS preis_min, max(o.purchase_price) AS preis_max, "
            "min(m.year) AS jahr_min, max(m.year) AS jahr_max, count(DISTINCT m.year) AS jahre " + base, args).fetchone()
        p = cn.execute(
            "SELECT coalesce(sum(p.quantity * coalesce(f.quantity, 1)),0) AS teile, coalesce(sum(CASE WHEN p.spare THEN p.quantity ELSE 0 END),0) AS ersatz, "
            "count(DISTINCT p.part_num) AS unique_teile, count(DISTINCT p.part_num || '/' || p.color_id) AS varianten, "
            "coalesce(sum(p.missing),0) AS missing, coalesce(sum(p.damaged),0) AS damaged, "
            "count(DISTINCT CASE WHEN p.missing > 0 THEN p.part_num || '/' || p.color_id END) AS missing_arten "
            "FROM owned_parts p LEFT JOIN owned_minifigs f ON f.owned_set_id = p.owned_set_id AND f.fig_num = p.fig_num "
            f"WHERE p.owned_set_id IN ({sets_in})", args).fetchone()
        f = cn.execute(
            "SELECT coalesce(sum(quantity),0) AS figs, count(DISTINCT fig_num) AS unique_figs, "
            "coalesce(sum(state = 'unvollstaendig'),0) AS unvollstaendig, coalesce(sum(state = 'komplett'),0) AS komplett "
            f"FROM v_fig_state WHERE owned_set_id IN ({sets_in})", args).fetchone()
        states = {r["state"]: r["n"] for r in cn.execute(
            f"SELECT s.state, count(*) AS n FROM v_set_state s WHERE s.id IN ({sets_in}) GROUP BY 1", args)}
        themes = cn.execute(
            "SELECT coalesce(m.theme_name, 'Ohne Thema') AS thema, count(*) AS sets, coalesce(sum(m.num_parts),0) AS teile, "
            "coalesce(sum(s.missing),0) AS missing, sum(s.state = 'komplett') AS komplett "
            + f"FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num JOIN collections col ON col.id = o.collection_id "
              f"JOIN v_set_state s ON s.id = o.id {w} GROUP BY 1 ORDER BY sets DESC, thema", args).fetchall()
        years = cn.execute("SELECT m.year AS jahr, count(*) AS sets, coalesce(sum(m.num_parts),0) AS teile " + base
                           + (" AND " if w else " WHERE ") + "m.year IS NOT NULL GROUP BY 1 ORDER BY 1", args).fetchall()
        per_coll = cn.execute(
            "SELECT col.slug, col.name, count(o.id) AS sets, coalesce(sum(m.num_parts),0) AS teile, "
            "coalesce(sum((SELECT sum(x.missing) FROM owned_parts x WHERE x.owned_set_id = o.id AND x.missing > 0)),0) AS missing, "
            "coalesce(sum(s.figs),0) AS figs, coalesce(sum(s.state = 'komplett'),0) AS komplett, coalesce(sum(s.state = 'unvollstaendig'),0) AS unvollstaendig, "
            "coalesce(sum(o.purchase_price),0) AS summe "
            "FROM collections col LEFT JOIN owned_sets o ON o.collection_id = col.id LEFT JOIN sets_meta m ON m.set_num = o.set_num "
            "LEFT JOIN v_set_state s ON s.id = o.id GROUP BY col.id ORDER BY col.sort").fetchall()
        wishes = cn.execute("SELECT count(*) AS n FROM wishes").fetchone()["n"]
        verteilung = []
        for fx in felder.alle(cn, gast=not darf(request)):
            if fx["type"] != "auswahl":
                continue
            n = {r["option_id"]: r["n"] for r in cn.execute(
                f"SELECT v.option_id, count(*) AS n FROM field_values v WHERE v.field_id = %s AND v.owned_set_id IN ({sets_in}) GROUP BY 1", [fx["id"], *args])}
            verteilung.append({"feld": fx, "zeilen": [(op, n.get(op["id"], 0)) for op in fx["optionen"]], "leer": o["sets"] - sum(n.values())})
        wert = cn.execute("SELECT count(pr.used_sold) AS sets, coalesce(sum(pr.used_sold),0) AS gebraucht, coalesce(sum(pr.new_sold),0) AS neu, count(pr.new_sold) AS sets_neu, "
                          "max(pr.fetched_at) AS stand " + base.replace(" JOIN collections col", " LEFT JOIN set_prices pr ON pr.set_num = o.set_num JOIN collections col", 1), args).fetchone()
        wert_coll = {r["slug"]: r["w"] for r in cn.execute(
            "SELECT col.slug, coalesce(sum(pr.used_sold),0) AS w FROM collections col LEFT JOIN owned_sets o ON o.collection_id = col.id "
            "LEFT JOIN set_prices pr ON pr.set_num = o.set_num GROUP BY col.slug")}
    # Jahresachse lückenlos, damit Lücken als Lücken sichtbar sind
    by_year = {y["jahr"]: y for y in years}
    achse = [by_year.get(j, {"jahr": j, "sets": 0, "teile": 0}) for j in range(o["jahr_min"], o["jahr_max"] + 1)] if years else []
    top = max(years, key=lambda y: y["sets"]) if years else None
    # Achsen-Obergrenze auf eine runde Zahl, damit die halbe Höhe ein glatter Wert ist
    hoch = top["sets"] if top else 1
    schritt = next(s for s in (2, 10, 20, 50, 100, 200, 500, 1000, 5000) if hoch <= s * 10)
    achse_max = max(schritt, -(-hoch // schritt) * schritt)
    return page(request, "stats.html", o=o, tl=p, fg=f, states=states, themes=themes, achse=achse, years=years, top=top,
                jahr_max_sets=achse_max, thema_max=max((t["sets"] for t in themes), default=1),
                per_coll=per_coll, wishes=wishes, verteilung=verteilung, wert=wert, wert_coll=wert_coll, preise_aktiv=prices.enabled(), waehrung=prices.CURRENCY, f=dict(c=c))


# ---------------------------------------------------------------- Wunschliste
EOL_SQL = ("coalesce(w.eol_date, r.retire_date) AS eol, (w.eol_date IS NOT NULL) AS eol_manuell, "
           "CASE WHEN coalesce(w.eol_date, r.retire_date) IS NULL THEN NULL "
           "     WHEN coalesce(w.eol_date, r.retire_date) < date('now', 'localtime') THEN 'vorbei' "
           "     WHEN coalesce(w.eol_date, r.retire_date) <= date('now', 'localtime', '+6 months') THEN 'bald' ELSE 'ok' END AS eol_status, "
           "CAST(julianday(coalesce(w.eol_date, r.retire_date)) - julianday(date('now', 'localtime')) AS INTEGER) AS eol_tage")


def _datum(v):
    """Datum aus einem Formular: leer -> None, sonst ISO (YYYY-MM-DD) oder Fehler 400."""
    v = (v or "").strip()
    if not v:
        return None
    try:
        return dt.date.fromisoformat(v).isoformat()
    except ValueError:
        raise HTTPException(400, "Datum nicht lesbar")


WISH_SORTS = {
    "eol": ("(eol IS NULL), eol {d}", "auf"), "name": ("m.name COLLATE NOCASE {d}", "auf"),
    "nummer": ("(CAST(m.number AS INTEGER) = 0), CAST(m.number AS INTEGER) {d}", "auf"),
    "thema": ("(m.theme_name IS NULL), m.theme_name COLLATE NOCASE {d}", "auf"), "jahr": ("(m.year IS NULL), m.year {d}", "ab"),
    "teile": ("(m.num_parts IS NULL), m.num_parts {d}", "ab"), "fuer": ("(col.sort IS NULL), col.sort {d}", "auf"),
    "notiz": ("(w.note IS NULL), w.note COLLATE NOCASE {d}", "auf"), "neu": ("w.created_at {d}, w.id {d}", "ab"),
    "preis": ("(ao.bestpreis IS NULL), ao.bestpreis {d}", "auf"),
}


@app.get("/wunschliste")
def wishlist(request: Request, sort: str = "eol", richtung: str = ""):
    sort, richtung = _richtung(sort, richtung, WISH_SORTS, "eol")
    order = WISH_SORTS[sort][0].format(d="DESC" if richtung == "ab" else "ASC") + ", m.name"
    with db.conn() as c:
        rows = c.execute(
            "SELECT w.*, m.number, m.name, m.year, m.theme_name, m.num_parts, m.image, m.brand, m.is_custom, col.name AS coll_name, "
            "(SELECT count(*) FROM owned_sets o WHERE o.set_num = w.set_num) AS owned, " + EOL_SQL + " "
            "FROM wishes w JOIN sets_meta m ON m.set_num = w.set_num LEFT JOIN collections col ON col.id = w.collection_id "
            "LEFT JOIN wish_offers ao ON ao.set_num = w.set_num "
            "LEFT JOIN cat_retired r ON r.number = m.number AND m.is_custom = 0 ORDER BY " + order).fetchall()
        fs = [f for f in felder.alle(c) if f["system"] != "exemplar"]
        ang = angebote.fuer(c) if darf(request) else {}                       # Händlerpreise nur für Angemeldete, nicht für Gäste
        ang_info = angebote.info(c) if darf(request) else None
        if ang_info and not ang_info["aktiv"] and not ang_info["sets"]:        # nie eingeschaltet: Wunschliste ohne Preisspalte und Hinweis
            ang_info = None
    return page(request, "wishlist.html", ang=ang, ang_info=ang_info, rows=rows, felder=fs, katalog=catalog.info(), sort=sort, f=dict(sort=sort, richtung=richtung),
                std={k: v[1] for k, v in WISH_SORTS.items()}, auslauf=catalog.retired_info(),
                bald=sum(1 for r in rows if r["eol_status"] == "bald"))


@app.post("/wunschliste/{wid}/bearbeiten")
def wish_edit(request: Request, wid: int, eol_date: str = Form(""), note: str = Form(""), collection_id: str = Form("")):
    with db.conn() as c:
        n = c.execute("UPDATE wishes SET eol_date = %s, note = %s, collection_id = %s WHERE id = %s",
                      (_datum(eol_date), note.strip() or None, _num(collection_id, int), wid)).rowcount
    if not n:
        raise HTTPException(404)
    flash(request, "Wunsch gespeichert.")
    return RedirectResponse("/wunschliste", status_code=303)


@app.post("/wunschliste/anlegen")
def wish_add(request: Request, art: str = Form("lego"), set_num: str = Form(""), collection_id: str = Form(""), note: str = Form(""),
             eol_date: str = Form(""),
             brand: str = Form(""), name: str = Form(""), number: str = Form(""), year: str = Form(""), num_parts: str = Form(""), image: str = Form(""),
             bild: UploadFile | None = File(None)):
    with db.conn() as c:
        if art == "fremd":
            sn = _custom_meta(c, brand, name, number, year, num_parts, _save_upload(bild) or image)
        else:
            sn = set_num.strip()
            if sn and "-" not in sn:
                sn += "-1"
            if not catalog.ensure_meta(c, sn):
                flash(request, f"Set {sn or '(leer)'} ist nicht im Katalog. Als Fremdset eintragen oder Katalog aktualisieren.", "warn")
                return RedirectResponse("/wunschliste", status_code=303)
        c.execute("INSERT INTO wishes (set_num, collection_id, note, eol_date) VALUES (%s,%s,%s,%s) "
                  "ON CONFLICT (set_num) DO UPDATE SET note = EXCLUDED.note, collection_id = EXCLUDED.collection_id, eol_date = coalesce(EXCLUDED.eol_date, wishes.eol_date)",
                  (sn, _num(collection_id, int), note.strip() or None, _datum(eol_date)))
    flash(request, "Auf die Wunschliste gesetzt.")
    return RedirectResponse("/wunschliste", status_code=303)


@app.post("/wunschliste/{wid}/gekauft")
def wish_bought(request: Request, wid: int, collection_id: int = Form(...), purchase_price: str = Form(""), purchase_date: str = Form(""),
                purchase_location: str = Form(""), form: dict = Depends(formular)):
    """Übertrag in eine Sammlung: Besitz-Eintrag mit Inventar anlegen, Wunsch entfernen (eine Transaktion)."""
    with db.conn() as c:
        w = c.execute("SELECT w.*, m.is_custom FROM wishes w JOIN sets_meta m ON m.set_num = w.set_num WHERE w.id = %s", (wid,)).fetchone()
        if not w:
            raise HTTPException(404)
        extra = dict(purchase_price=_num(purchase_price), purchase_date=purchase_date or None, purchase_location=purchase_location.strip() or None,
                     description=w["note"])
        oid, note = catalog.add_owned_set(c, w["set_num"], collection_id, source="Wunschliste", **extra)
        if w["is_custom"]:
            note = ""
        _labels(c, oid, form)
        felder.exemplar_vergeben(c, w["set_num"])
        c.execute("DELETE FROM wishes WHERE id = %s", (wid,))
    flash(request, "Gekauft und in die Sammlung übernommen. " + note, "warn" if note else "ok")
    return RedirectResponse(f"/sets/{oid}", status_code=303)


@app.post("/wunschliste/{wid}/loeschen")
def wish_delete(request: Request, wid: int):
    with db.conn() as c:
        c.execute("DELETE FROM wishes WHERE id = %s", (wid,))
    flash(request, "Wunsch entfernt.")
    return RedirectResponse("/wunschliste", status_code=303)


# ---------------------------------------------------------------- Verwaltung
@app.get("/verwaltung")
def admin(request: Request):
    with db.conn() as c:
        fs = felder.alle(c)
        for f in fs:
            f["n"] = c.execute("SELECT count(*) AS n FROM field_values WHERE field_id = %s", (f["id"],)).fetchone()["n"]
            for op in f["optionen"]:
                op["n"] = c.execute("SELECT count(*) AS n FROM field_values WHERE option_id = %s", (op["id"],)).fetchone()["n"]
        umst = felder.umstellung(c)
        umst_bericht = db.get_setting(c, "umstellung_bericht", None)
        tags = c.execute("SELECT t.*, (SELECT count(*) FROM set_tags x WHERE x.tag_id = t.id) AS n FROM tags t ORDER BY name").fetchall()
        reports = db.get_setting(c, "import_reports", [])
        colls = c.execute("SELECT col.*, (SELECT count(*) FROM owned_sets o WHERE o.collection_id = col.id) AS n, "
                          "(SELECT count(*) FROM wishes w WHERE w.collection_id = col.id) AS w FROM collections col ORDER BY sort, id").fetchall()
        reste = c.execute("SELECT count(*) AS n FROM sets_meta WHERE set_num NOT IN (SELECT set_num FROM owned_sets) AND set_num NOT IN (SELECT set_num FROM wishes)").fetchone()["n"]
        ohne_inv = c.execute("SELECT o.id, m.number, m.name FROM owned_sets o JOIN sets_meta m ON m.set_num = o.set_num WHERE m.is_custom = 0 "
                             "AND NOT EXISTS (SELECT 1 FROM owned_parts p WHERE p.owned_set_id = o.id) ORDER BY m.name").fetchall()
        preisinfo = prices.info(c)
        ang_info = angebote.info(c)
        counts = c.execute("SELECT (SELECT count(*) FROM owned_sets) AS sets, (SELECT count(*) FROM owned_parts) AS teile, (SELECT count(*) FROM owned_minifigs) AS figuren").fetchone()
    return page(request, "admin.html", colls=colls, felder=fs, umst=umst, umst_bericht=umst_bericht, typen=felder.TYPEN, farben=felder.FARBEN, tags=tags, reports=reports[::-1], counts=counts, katalog=catalog.info(),
                kat_state=catalog.state, album=album.status(), auslauf=catalog.retired_info(), sicherungen=backup.files(), sich_fehler=backup.state["error"],
                sich_behalten=backup.KEEP, reste=reste, ohne_inv=ohne_inv, preisinfo=preisinfo, ang_info=ang_info)


@app.post("/verwaltung/katalog")
def admin_catalog(request: Request):
    if catalog.state["running"]:
        flash(request, "Der Katalog wird bereits aktualisiert.", "warn")
    else:
        catalog.state["retired_error"] = ""
        threading.Thread(target=catalog.refresh, daemon=True).start()
        flash(request, "Katalog-Aktualisierung gestartet. Das dauert etwa eine Minute; Seite danach neu laden.")
    return RedirectResponse("/verwaltung", status_code=303)


@app.post("/verwaltung/sicherung")
def admin_backup(request: Request):
    try:
        name = backup.run()
        flash(request, f"Sicherung angelegt: {name}")
    except Exception as e:
        flash(request, f"Sicherung fehlgeschlagen: {e}", "warn")
    return RedirectResponse("/verwaltung#sicherung", status_code=303)


@app.get("/verwaltung/sicherung/{name}")
def admin_backup_download(name: str):
    if not re.fullmatch(r"brickvault-\d{4}-\d{2}-\d{2}(-[a-z-]+)?\.db\.gz", name) or not (backup.DIR / name).exists():
        raise HTTPException(404)
    return FileResponse(backup.DIR / name, filename=name, media_type="application/gzip")


@app.post("/verwaltung/aufraeumen")
def admin_cleanup(request: Request):
    """Stammdaten entfernen, die zu keinem Set und keinem Wunsch mehr gehören, samt deren Preisen und hochgeladenen Bildern."""
    with db.conn() as c:
        n = c.execute("DELETE FROM sets_meta WHERE set_num NOT IN (SELECT set_num FROM owned_sets) AND set_num NOT IN (SELECT set_num FROM wishes)").rowcount
        c.execute("DELETE FROM set_prices WHERE set_num NOT IN (SELECT set_num FROM sets_meta)")
        benutzt = {r["image"].rsplit("/", 1)[-1] for r in c.execute("SELECT image FROM sets_meta WHERE image LIKE '/upload/%'")}
        # Bilder gelöschter Sets behalten, solange sich das Löschen noch rückgängig machen lässt
        for r in c.execute("SELECT undo FROM changes WHERE undo LIKE '%/upload/%'"):
            benutzt |= set(re.findall(r"/upload/([0-9a-f]{20}\.\w+)", r["undo"]))
    bilder = 0
    ordner = DATA_DIR / "uploads"
    if ordner.is_dir():
        for f in ordner.iterdir():
            if f.name not in benutzt:
                f.unlink(missing_ok=True)
                bilder += 1
    flash(request, f"Aufgeräumt: {n} verwaiste Stammdatensätze" + (f" und {bilder} unbenutzte Bilder" if bilder else "") + " entfernt.")
    return RedirectResponse("/verwaltung#aufraeumen", status_code=303)


@app.post("/verwaltung/angebote")
def admin_offers(request: Request, aktion: str = Form("abrufen"), aktiv: str = Form("")):
    """Händlerangebote für die Wunschliste: ein-/ausschalten oder sofort abrufen (auch vom Knopf in der Wunschliste)."""
    with db.conn() as c:
        if aktion == "schalten":
            db.set_setting(c, "angebote_aktiv", bool(aktiv))
            flash(request, "Händlerangebote werden täglich abgerufen." if aktiv else "Händlerangebote werden nicht mehr abgerufen. Gespeicherte Preise bleiben stehen.")
            return RedirectResponse("/verwaltung#angebote", status_code=303)
        an = angebote.aktiv(c)
    if aktion == "test":                                                     # echte Probeanfrage, speichert nichts; geht auch bei ausgeschaltetem Abruf
        ok, text = angebote.test()
        flash(request, text, "ok" if ok else "warn")
        return RedirectResponse("/verwaltung#angebote", status_code=303)
    if not an:
        flash(request, "Der Abruf der Händlerangebote ist in der Verwaltung ausgeschaltet.", "warn")
    elif angebote.state["running"]:
        flash(request, "Der Abruf läuft bereits.", "warn")
    else:
        threading.Thread(target=angebote.refresh, kwargs={"alle": True}, daemon=True).start()
        flash(request, "Abruf gestartet. Das läuft im Hintergrund, rund zwei Sekunden je Set; danach die Seite neu laden.")
    return back(request, "/wunschliste")


@app.post("/verwaltung/preise")
def admin_prices(request: Request):
    if not prices.enabled():
        flash(request, "BrickLink-Zugangsdaten fehlen in der .env.", "warn")
    elif prices.state["running"]:
        flash(request, "Der Preisabruf läuft bereits.", "warn")
    else:
        prices.state["error"] = ""
        threading.Thread(target=prices.refresh, daemon=True).start()
        flash(request, "Preisabruf gestartet. Das läuft im Hintergrund, rund zwei Sekunden je Set.")
    return RedirectResponse("/verwaltung#preise", status_code=303)


@app.post("/verwaltung/umstellung")
def admin_migrate(request: Request):
    """Alte Klick-Status und sprechende Tags in Felder überführen. Vorher wird gesichert."""
    try:
        backup.run()
    except Exception as e:
        flash(request, f"Umstellung nicht gestartet, weil die Sicherung davor fehlschlug: {e}", "warn")
        return RedirectResponse("/verwaltung#felder", status_code=303)
    with db.conn() as c:
        v = felder.umstellung(c, ausfuehren=True)
    flash(request, f"Umgestellt: {sum(n for _, n in v['zeilen'])} Feldwerte gesetzt, {v['nummeriert']} Exemplare nummeriert. Der Stand davor liegt in der heutigen Sicherung.")
    return RedirectResponse("/verwaltung#felder", status_code=303)


@app.post("/verwaltung/feld")
def admin_field(request: Request, aktion: str = Form(...), id: str = Form(""), name: str = Form(""), type: str = Form("text"), sort: str = Form(""),
                guest: str = Form(""), in_table: str = Form(""), option_id: str = Form(""), color: str = Form(""), confirms: str = Form(""), standard: str = Form("")):
    name = name.strip()
    try:
        with db.conn() as c:
            f = c.execute("SELECT * FROM fields WHERE id = %s", (int(id),)).fetchone() if id.isdigit() else None
            if aktion == "neu":
                if not name or type not in felder.TYPEN:
                    raise ValueError("Name und Art angeben.")
                nxt = c.execute("SELECT coalesce(max(sort), 0) + 1 AS n FROM fields").fetchone()["n"]
                c.execute("INSERT INTO fields (name, type, sort) VALUES (%s,%s,%s)", (name, type, nxt))
                flash(request, f"Feld „{name}“ angelegt.")
            elif aktion == "speichern" and f:
                if not name:
                    raise ValueError("Name fehlt.")
                c.execute("UPDATE fields SET name = %s, guest = %s, in_table = %s, sort = coalesce(%s, sort) WHERE id = %s", (name, int(bool(guest)), int(bool(in_table)), _num(sort, int), f["id"]))
                flash(request, "Feld gespeichert.")
            elif aktion == "loeschen" and f:
                if f["system"]:
                    raise ValueError(f"„{f['name']}“ hat eine eingebaute Funktion und lässt sich nicht löschen.")
                c.execute("DELETE FROM fields WHERE id = %s", (f["id"],))
                flash(request, f"Feld „{f['name']}“ mit allen Werten gelöscht.")
            elif aktion == "wert_neu" and f and f["type"] == "auswahl":
                if not name:
                    raise ValueError("Name des Werts fehlt.")
                nxt = c.execute("SELECT coalesce(max(sort), 0) + 1 AS n FROM field_options WHERE field_id = %s", (f["id"],)).fetchone()["n"]
                c.execute("INSERT INTO field_options (field_id, name, sort) VALUES (%s,%s,%s)", (f["id"], name, nxt))
                flash(request, f"Wert „{name}“ angelegt.")
            elif aktion == "wert_speichern" and f and option_id.isdigit():
                if not name or color not in felder.FARBEN:
                    raise ValueError("Name fehlt.")
                if standard:
                    c.execute("UPDATE field_options SET standard = 0 WHERE field_id = %s", (f["id"],))
                c.execute("UPDATE field_options SET name = %s, color = %s, confirms = %s, standard = %s, sort = coalesce(%s, sort) WHERE id = %s AND field_id = %s",
                          (name, color, int(bool(confirms)) if f["system"] == "set_status" else 0, int(bool(standard)), _num(sort, int), int(option_id), f["id"]))
                if f["system"] == "set_status":
                    felder.sync_confirmed(c)
                flash(request, "Wert gespeichert.")
            elif aktion == "wert_loeschen" and f and option_id.isdigit():
                if f["system"] == "set_status":      # Sets mit diesem Wert sind danach ohne Status und damit nicht mehr bestätigt
                    c.execute("UPDATE owned_sets SET confirmed = 0 WHERE id IN (SELECT owned_set_id FROM field_values WHERE option_id = %s AND field_id = %s)", (int(option_id), f["id"]))
                c.execute("DELETE FROM field_options WHERE id = %s AND field_id = %s", (int(option_id), f["id"]))
                flash(request, "Wert gelöscht. Sets, die ihn trugen, sind bei diesem Feld jetzt leer.")
            else:
                raise HTTPException(400)
    except ValueError as e:
        flash(request, str(e), "warn")
    except sqlite3.IntegrityError:
        flash(request, f"„{name}“ gibt es schon.", "warn")
    return RedirectResponse("/verwaltung#felder", status_code=303)


@app.post("/verwaltung/album")
def admin_album(request: Request, url: str = Form(""), public_url: str = Form("")):
    try:
        st = album.save(url, public_url)
    except ValueError as e:
        flash(request, str(e), "warn")
        return RedirectResponse("/verwaltung#album", status_code=303)
    if not st["konfiguriert"]:
        flash(request, "Sammelalbum ist nicht mehr angebunden.")
    elif st["fehler"]:
        flash(request, f"Gespeichert, aber das Album antwortet nicht: {st['fehler']}", "warn")
    else:
        flash(request, f"Sammelalbum angebunden: {st['figuren']} Figuren gefunden.")
    return RedirectResponse("/verwaltung#album", status_code=303)


def _slug(c, name):
    """Kurzname für Adressen: aus dem Namen abgeleitet, eindeutig. Bleibt beim Umbenennen gleich."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")).strip("-") or "sammlung"
    if base in ("alle", "album"):          # in Adressen bereits vergeben
        base += "-1"
    slug, n = base, 2
    while c.execute("SELECT 1 FROM collections WHERE slug = %s", (slug,)).fetchone():
        slug, n = f"{base}-{n}", n + 1
    return slug


@app.post("/verwaltung/sammlung")
def admin_collection(request: Request, aktion: str = Form(...), id: str = Form(""), name: str = Form(""), sort: str = Form(""), ziel: str = Form("")):
    name = name.strip()
    with db.conn() as c:
        if aktion == "neu":
            if not name:
                flash(request, "Name fehlt.", "warn")
            elif c.execute("SELECT 1 FROM collections WHERE lower(name) = lower(%s)", (name,)).fetchone():
                flash(request, f"„{name}“ gibt es schon.", "warn")
            else:
                nxt = c.execute("SELECT coalesce(max(sort), 0) + 1 AS n FROM collections").fetchone()["n"]
                c.execute("INSERT INTO collections (slug, name, sort) VALUES (%s,%s,%s)", (_slug(c, name), name, nxt))
                flash(request, f"Sammlung „{name}“ angelegt.")
        elif aktion == "speichern" and id.isdigit():
            if not name:
                flash(request, "Name fehlt.", "warn")
            elif c.execute("SELECT 1 FROM collections WHERE lower(name) = lower(%s) AND id <> %s", (name, int(id))).fetchone():
                flash(request, f"„{name}“ gibt es schon.", "warn")
            else:
                c.execute("UPDATE collections SET name = %s, sort = coalesce(%s, sort) WHERE id = %s", (name, _num(sort, int), int(id)))
                flash(request, "Sammlung gespeichert.")
        elif aktion == "loeschen" and id.isdigit():
            cid = int(id)
            col = c.execute("SELECT name, (SELECT count(*) FROM owned_sets WHERE collection_id = collections.id) AS n FROM collections WHERE id = %s", (cid,)).fetchone()
            if not col:
                raise HTTPException(404)
            if c.execute("SELECT count(*) AS n FROM collections").fetchone()["n"] <= 1:
                flash(request, "Die letzte Sammlung lässt sich nicht löschen.", "warn")
            elif col["n"] and not (ziel.isdigit() and int(ziel) != cid and c.execute("SELECT 1 FROM collections WHERE id = %s", (int(ziel),)).fetchone()):
                flash(request, f"„{col['name']}“ enthält {col['n']} Sets. Wähle eine Sammlung, in die sie verschoben werden.", "warn")
            else:
                if col["n"]:
                    c.execute("UPDATE owned_sets SET collection_id = %s WHERE collection_id = %s", (int(ziel), cid))
                c.execute("UPDATE wishes SET collection_id = %s WHERE collection_id = %s", (int(ziel) if ziel.isdigit() and int(ziel) != cid else None, cid))
                c.execute("DELETE FROM collections WHERE id = %s", (cid,))
                flash(request, f"Sammlung „{col['name']}“ gelöscht" + (f", {col['n']} Sets verschoben." if col["n"] else "."))
        else:
            raise HTTPException(400)
    return RedirectResponse("/verwaltung#sammlungen", status_code=303)


@app.post("/verwaltung/etikett")
def admin_label(request: Request, art: str = Form(...), aktion: str = Form(...), id: str = Form(""), name: str = Form("")):
    table = {"tag": "tags"}.get(art)
    if not table:
        raise HTTPException(400)
    name = name.strip()
    with db.conn() as c:
        try:
            if aktion == "neu" and name:
                c.execute(f"INSERT INTO {table} (name) VALUES (%s) ON CONFLICT DO NOTHING", (name,))
            elif aktion == "umbenennen" and name and id.isdigit():
                c.execute(f"UPDATE {table} SET name = %s WHERE id = %s", (name, int(id)))
            elif aktion == "loeschen" and id.isdigit():
                c.execute(f"DELETE FROM {table} WHERE id = %s", (int(id),))
        except sqlite3.IntegrityError:
            c.rollback()
            flash(request, f"„{name}“ gibt es schon.", "warn")
    return RedirectResponse("/verwaltung#etiketten", status_code=303)
