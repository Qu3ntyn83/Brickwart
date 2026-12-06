"""Marktwerte von BrickLink (Preisführer, Durchschnitt der Verkäufe der letzten 6 Monate).

Zugangsdaten kommen aus der Umgebung (.env), dieselben Namen wie beim Minifiguren-Sammelalbum:
BL_CONSUMER_KEY, BL_CONSUMER_SECRET, BL_TOKEN_VALUE, BL_TOKEN_SECRET.
Geheimnisse gehören nicht in die Datenbank – die wird gesichert und ist über die Verwaltung herunterladbar.
"""
import base64
import datetime as dt
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from urllib.parse import quote, urlencode

import httpx

from . import db

log = logging.getLogger("brickvault.prices")
API = "https://api.bricklink.com/api/store/v1"
CURRENCY = os.environ.get("PRICE_CURRENCY", "EUR").upper()
REFRESH_DAYS = int(os.environ.get("PRICE_REFRESH_DAYS", "30"))
DAILY_LIMIT = int(os.environ.get("BL_DAILY_CALLS", "3000"))      # BrickLink erlaubt 5000 am Tag
PAUSE = float(os.environ.get("BL_PAUSE_SECONDS", "1.0"))
_lock = threading.Lock()
state = {"running": False, "error": "", "calls_day": "", "calls": 0}


def creds():
    c = {k: os.environ.get(k, "").strip() for k in ("BL_CONSUMER_KEY", "BL_CONSUMER_SECRET", "BL_TOKEN_VALUE", "BL_TOKEN_SECRET")}
    return c if all(c.values()) else None


def enabled():
    return creds() is not None


def _enc(v):
    return quote(str(v), safe="-._~")


def oauth_header(method, url, params, cr, nonce=None, timestamp=None):
    """OAuth-1.0a-Kopfzeile (HMAC-SHA1) nach RFC 5849."""
    oauth = {"oauth_consumer_key": cr["BL_CONSUMER_KEY"], "oauth_token": cr["BL_TOKEN_VALUE"], "oauth_signature_method": "HMAC-SHA1",
             "oauth_timestamp": str(timestamp or int(time.time())), "oauth_nonce": nonce or secrets.token_hex(12), "oauth_version": "1.0"}
    pairs = sorted((_enc(k), _enc(v)) for k, v in [*params.items(), *oauth.items()])
    base = "&".join([method.upper(), _enc(url), _enc("&".join(f"{k}={v}" for k, v in pairs))])
    key = f"{_enc(cr['BL_CONSUMER_SECRET'])}&{_enc(cr['BL_TOKEN_SECRET'])}".encode()
    oauth["oauth_signature"] = base64.b64encode(hmac.new(key, base.encode(), hashlib.sha1).digest()).decode()
    return 'OAuth realm="", ' + ", ".join(f'{k}="{_enc(v)}"' for k, v in oauth.items())


class Fatal(Exception):
    """Zugangsdaten abgelehnt oder Limit erreicht: Lauf abbrechen statt weiterzufragen."""


def _budget():
    day = dt.date.today().isoformat()
    if state["calls_day"] != day:
        state.update(calls_day=day, calls=0)
    return DAILY_LIMIT - state["calls"]


def guide(client, cr, item_no, condition):
    """Durchschnittspreis der Verkäufe für ein Set. condition: 'U' gebraucht, 'N' neu. -> (Preis oder None, Stückzahl)"""
    url = f"{API}/items/SET/{quote(item_no, safe='')}/price"
    params = {"guide_type": "sold", "new_or_used": condition, "currency_code": CURRENCY}
    state["calls"] += 1
    r = client.get(url + "?" + urlencode(params), headers={"Authorization": oauth_header("GET", url, params, cr)})
    if r.status_code in (401, 403, 429):
        raise Fatal(f"BrickLink antwortet mit HTTP {r.status_code}")
    r.raise_for_status()
    body = r.json()
    code = (body.get("meta") or {}).get("code")
    if code in (401, 403, 429):
        raise Fatal(f"BrickLink lehnt ab ({code}): {(body.get('meta') or {}).get('description') or (body.get('meta') or {}).get('message') or ''}".strip())
    if code == 404:
        return None, 0
    if code != 200:
        raise ValueError(f"BrickLink-Code {code}")
    d = body.get("data") or {}
    try:
        avg = float(d.get("avg_price") or 0)
    except (TypeError, ValueError):
        avg = 0
    return (round(avg, 2) if avg > 0 else None), int(d.get("total_quantity") or 0)


def due_sets(c, limit):
    """LEGO-Sets im Bestand oder auf der Wunschliste ohne Preis oder mit veraltetem Preis, älteste zuerst."""
    cutoff = (dt.datetime.now() - dt.timedelta(days=REFRESH_DAYS)).isoformat(timespec="seconds")
    return [r["set_num"] for r in c.execute(
        "SELECT m.set_num FROM sets_meta m LEFT JOIN set_prices p ON p.set_num = m.set_num "
        "WHERE m.is_custom = 0 AND m.brand = 'LEGO' AND (m.set_num IN (SELECT set_num FROM owned_sets) OR m.set_num IN (SELECT set_num FROM wishes)) "
        "AND (p.fetched_at IS NULL OR p.fetched_at < %s) ORDER BY (p.fetched_at IS NOT NULL), p.fetched_at LIMIT %s", (cutoff, limit))]


def refresh(client=None):
    """Fällige Preise holen, gedrosselt. Bricht bei abgelehnten Zugangsdaten oder Limit sofort ab."""
    cr = creds()
    if not cr or not _lock.acquire(blocking=False):
        return 0
    state.update(running=True, error="")
    done = 0
    own = client is None
    client = client or httpx.Client(timeout=30)
    try:
        with db.conn() as c:
            todo = due_sets(c, max(0, _budget() // 2))
        for i, sn in enumerate(todo):
            if _budget() < 2:
                break
            try:
                used, uq = guide(client, cr, sn, "U")
                new, nq = guide(client, cr, sn, "N")
                err = None
            except Fatal:
                raise
            except Exception as e:      # ein einzelnes Set darf den Lauf nicht stoppen
                used = uq = new = nq = None
                err = f"{type(e).__name__}: {e}"[:200]
            with db.conn() as c:
                c.execute("INSERT INTO set_prices (set_num, used_sold, used_qty, new_sold, new_qty, currency, fetched_at, error) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                          "ON CONFLICT (set_num) DO UPDATE SET used_sold = coalesce(excluded.used_sold, CASE WHEN excluded.error IS NULL THEN NULL ELSE set_prices.used_sold END), "
                          "used_qty = excluded.used_qty, new_sold = coalesce(excluded.new_sold, CASE WHEN excluded.error IS NULL THEN NULL ELSE set_prices.new_sold END), "
                          "new_qty = excluded.new_qty, currency = excluded.currency, fetched_at = excluded.fetched_at, error = excluded.error",
                          (sn, used, uq, new, nq, CURRENCY, dt.datetime.now().isoformat(timespec="seconds"), err))
            done += 1
            if PAUSE and i < len(todo) - 1:
                time.sleep(PAUSE)
    except Fatal as e:
        state["error"] = str(e)
        log.warning("Preisabruf abgebrochen: %s", e)
    except Exception as e:
        state["error"] = f"{type(e).__name__}: {e}"
        log.exception("Preisabruf fehlgeschlagen")
    finally:
        if own:
            client.close()
        state["running"] = False
        _lock.release()
    return done


def info(c):
    r = c.execute("SELECT count(*) AS n, count(used_sold) AS mit, max(fetched_at) AS zuletzt FROM set_prices").fetchone()
    return {"aktiv": enabled(), "waehrung": CURRENCY, "sets": r["n"], "mit_preis": r["mit"], "zuletzt": r["zuletzt"],
            "offen": len(due_sets(c, 100000)), **state}


def scheduler():
    """Hintergrundthread: holt alle 6 Stunden fällige Preise, sofern Zugangsdaten gesetzt sind."""
    ev = threading.Event()
    ev.wait(60)
    while True:
        try:
            if enabled() and not state["error"]:
                refresh()
        except Exception:
            log.exception("Preis-Planer")
        ev.wait(6 * 3600)
