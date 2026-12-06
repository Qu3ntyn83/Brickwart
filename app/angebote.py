"""Händlerangebote für die Wunschliste: die günstigsten Neuware-Angebote je Set, geholt vom Preisvergleich Brickfact.

Quelle ist der öffentliche, schlüssellose MCP-Server von Brickfact (https://mcp.brickfact.com/mcp, Werkzeug get_set_offers).
Der Dienst ist geteilt und begrenzt, deshalb fragt BrickVault sparsam: jedes Set höchstens einmal am Tag, mit Pause
zwischen den Anfragen, und bei HTTP 429 wird der Lauf abgebrochen. Direktlinks zum Händler liefert Brickfact nicht,
verlinkt wird die Vergleichsseite des Sets. Der Lagerbestand ist ungeprüft.
"""
import datetime as dt
import json
import logging
import os
import threading
import time

import httpx

from . import db

log = logging.getLogger("brickvault.angebote")
URL = os.environ.get("OFFER_URL", "https://mcp.brickfact.com/mcp")
MARKT = os.environ.get("OFFER_MARKET", "DE").upper()
STUNDEN = int(os.environ.get("OFFER_REFRESH_HOURS", "20"))        # frühestens nach so vielen Stunden wird ein Set erneut gefragt
PAUSE = float(os.environ.get("OFFER_PAUSE_SECONDS", "2.0"))
BEHALTEN = 5                                                      # so viele Angebote je Set werden gespeichert, gezeigt werden zwei
_lock = threading.Lock()
state = {"running": False, "error": ""}


class Stopp(Exception):
    """Der Dienst bremst oder lehnt ab: Lauf beenden statt weiterzufragen."""


def aktiv(c):
    """Der Abruf ist freiwillig: bei neuen Installationen aus, einzuschalten in der Verwaltung.

    Wer die Händlerpreise schon nutzte, bevor es den Schalter gab (es liegen Angebote vor), bleibt eingeschaltet.
    """
    v = db.get_setting(c, "angebote_aktiv", None)
    if v is None:
        return c.execute("SELECT 1 FROM wish_offers LIMIT 1").fetchone() is not None
    return bool(v)


def set_id(set_num):
    """'75429-1' -> 75429. Brickfact kennt nur die Nummer; Varianten (-2 …) und Fremdsets werden übergangen."""
    kopf, _, variante = (set_num or "").partition("-")
    return int(kopf) if kopf.isdigit() and variante in ("", "1") else None


def rang(a):
    """Sortierwert eines Angebots: Gesamtpreis, wenn der Versand bekannt ist, sonst der Artikelpreis."""
    return a["total"] if a.get("shipping") is not None and a.get("total") is not None else a["item_price"]


def hole(client, nummer):
    """Angebote für ein Set -> dict mit 'offers' (günstigste zuerst) und 'comparison_url', oder None, wenn Brickfact das Set nicht kennt."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_set_offers", "arguments": {"set_id": nummer, "market": MARKT, "language": "de"}}}
    r = client.post(URL, json=body, headers={"Accept": "application/json, text/event-stream", "User-Agent": "BrickVault (private Sammlungsverwaltung)"})
    if r.status_code == 429:
        raise Stopp(f"Brickfact bremst (HTTP 429, erneut in {r.headers.get('Retry-After', '?')} s)")
    if r.status_code in (401, 403):
        raise Stopp(f"Brickfact lehnt ab (HTTP {r.status_code})")
    r.raise_for_status()
    text = r.text
    if "text/event-stream" in r.headers.get("content-type", ""):          # Antwort als Ereignisstrom: die letzte data-Zeile trägt das Ergebnis
        zeilen = [z[5:].strip() for z in text.splitlines() if z.startswith("data:")]
        text = zeilen[-1] if zeilen else "{}"
    antwort = json.loads(text)
    res = antwort.get("result") or {}
    if antwort.get("error") or res.get("isError"):
        meldung = (antwort.get("error") or {}).get("message") or " ".join(x.get("text", "") for x in res.get("content") or [])
        if "not found" in meldung.lower() or "nicht gefunden" in meldung.lower() or "unknown set" in meldung.lower():
            return None
        raise ValueError(meldung[:200] or "Fehler ohne Text")
    sc = res.get("structuredContent") or {}
    gut = []
    for a in sc.get("offers") or []:
        try:
            item = float(a["item_price"])
        except (KeyError, TypeError, ValueError):
            continue
        ship = a.get("shipping")
        ship = float(ship) if isinstance(ship, (int, float)) else None           # unbekannter Versand bleibt unbekannt, nie kostenlos
        gut.append({"retailer": str(a.get("retailer") or "Händler")[:80], "item_price": round(item, 2), "shipping": None if ship is None else round(ship, 2),
                    "total": None if ship is None else round(item + ship, 2), "feed_updated_at": a.get("feed_updated_at")})
    gut.sort(key=lambda a: (rang(a), a["retailer"]))
    link = sc.get("comparison_url") or ""
    return {"offers": gut, "comparison_url": link if link.startswith("https://brickfact.com/") else ""}


def test(client=None):
    """Prüft die Verbindung mit echten Anfragen: Antwortet der Dienst, gibt es das Werkzeug noch, kommen Angebote in der erwarteten Form?

    Gibt (ok, Text) zurück. Speichert nichts. Zwei Anfragen: die Werkzeugliste und die Angebote für einen Wunsch (falls es einen gibt).
    """
    eigen = client is None
    client = client or httpx.Client(timeout=15)
    kopf = {"Accept": "application/json, text/event-stream", "User-Agent": "BrickVault (private Sammlungsverwaltung)"}
    try:
        t0 = time.monotonic()
        r = client.post(URL, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=kopf)
        ms = round((time.monotonic() - t0) * 1000)
        if r.status_code == 429:
            return False, f"Brickfact ist erreichbar, bremst aber gerade (HTTP 429, erneut in {r.headers.get('Retry-After', '?')} Sekunden)."
        if r.status_code != 200:
            return False, f"Brickfact antwortet mit HTTP {r.status_code}."
        text = r.text
        if "text/event-stream" in r.headers.get("content-type", ""):
            zeilen = [z[5:].strip() for z in text.splitlines() if z.startswith("data:")]
            text = zeilen[-1] if zeilen else "{}"
        namen = [w.get("name") for w in (json.loads(text).get("result") or {}).get("tools") or []]
        if "get_set_offers" not in namen:
            return False, f"Brickfact antwortet ({ms} ms), bietet die Angebotsabfrage aber nicht mehr an. Die Schnittstelle hat sich geändert."
        with db.conn() as c:
            w = c.execute("SELECT w.set_num, m.number, m.name FROM wishes w JOIN sets_meta m ON m.set_num = w.set_num LEFT JOIN wish_offers o ON o.set_num = w.set_num "
                          "WHERE m.is_custom = 0 AND m.brand = 'LEGO' ORDER BY (o.bestpreis IS NULL), w.id").fetchall()
        w = next((x for x in w if set_id(x["set_num"])), None)
        if not w:
            return True, f"Brickfact antwortet ({ms} ms) und bietet die Angebotsabfrage an. Ein Probeabruf entfällt, weil die Wunschliste kein LEGO-Set enthält."
        d = hole(client, set_id(w["set_num"]))
        if d is None:
            return True, f"Brickfact antwortet ({ms} ms), kennt das Probe-Set {w['number']} {w['name']} aber nicht."
        if not d["offers"]:
            return True, f"Brickfact antwortet ({ms} ms). Für das Probe-Set {w['number']} {w['name']} gibt es gerade kein Angebot."
        a = d["offers"][0]
        preis = f"{rang(a):.2f}".replace(".", ",")
        return True, (f"Brickfact funktioniert ({ms} ms). Probeabruf {w['number']} {w['name']}: {len(d['offers'])} Angebote, "
                      f"günstigstes {preis} € bei {a['retailer']}{'' if a['shipping'] is not None else ' zzgl. Versand'}.")
    except Stopp as e:
        return False, f"{e}."
    except httpx.TimeoutException:
        return False, "Brickfact antwortet nicht (Zeitüberschreitung nach 15 Sekunden)."
    except httpx.HTTPError as e:
        return False, f"Brickfact ist nicht erreichbar: {type(e).__name__}: {e}"[:300]
    except (ValueError, KeyError, TypeError) as e:
        return False, f"Brickfact antwortet, aber nicht in der erwarteten Form: {type(e).__name__}: {e}"[:300]
    finally:
        if eigen:
            client.close()


def faellig(c, stunden=None):
    """LEGO-Sets der Wunschliste ohne Abruf oder mit Abruf älter als STUNDEN, älteste zuerst."""
    grenze = (dt.datetime.now() - dt.timedelta(hours=STUNDEN if stunden is None else stunden)).isoformat(timespec="seconds")
    rows = c.execute("SELECT w.set_num FROM wishes w JOIN sets_meta m ON m.set_num = w.set_num LEFT JOIN wish_offers o ON o.set_num = w.set_num "
                     "WHERE m.is_custom = 0 AND m.brand = 'LEGO' AND (o.fetched_at IS NULL OR o.fetched_at < %s) ORDER BY (o.fetched_at IS NOT NULL), o.fetched_at", (grenze,)).fetchall()
    return [r["set_num"] for r in rows if set_id(r["set_num"])]


def refresh(client=None, alle=False):
    """Fällige Sets abfragen. alle=True (Knopf): alles, was älter als eine Stunde ist. Gibt die Zahl der abgefragten Sets zurück."""
    if not _lock.acquire(blocking=False):
        return 0
    state.update(running=True, error="")
    eigen, fertig = client is None, 0
    client = client or httpx.Client(timeout=30)
    try:
        with db.conn() as c:
            c.execute("DELETE FROM wish_offers WHERE set_num NOT IN (SELECT set_num FROM wishes)")      # gekauft oder entfernt
            todo = faellig(c, 1 if alle else None)
        for i, sn in enumerate(todo):
            try:
                d, err = hole(client, set_id(sn)), None
            except Stopp:
                raise
            except Exception as e:                       # ein einzelnes Set darf den Lauf nicht stoppen
                d, err = None, f"{type(e).__name__}: {e}"[:200]
            jetzt = dt.datetime.now().isoformat(timespec="seconds")
            with db.conn() as c:
                if err:                                  # alte Angebote bleiben stehen, nur Zeit und Fehler werden vermerkt
                    c.execute("INSERT INTO wish_offers (set_num, offers, fetched_at, error) VALUES (%s,'[]',%s,%s) "
                              "ON CONFLICT (set_num) DO UPDATE SET fetched_at = excluded.fetched_at, error = excluded.error", (sn, jetzt, err))
                else:
                    liste = (d or {}).get("offers") or []
                    c.execute("INSERT INTO wish_offers (set_num, offers, anzahl, bestpreis, comparison_url, fetched_at, error) VALUES (%s,%s,%s,%s,%s,%s,NULL) "
                              "ON CONFLICT (set_num) DO UPDATE SET offers = excluded.offers, anzahl = excluded.anzahl, bestpreis = excluded.bestpreis, "
                              "comparison_url = excluded.comparison_url, fetched_at = excluded.fetched_at, error = NULL",
                              (sn, json.dumps(liste[:BEHALTEN], ensure_ascii=False), len(liste), rang(liste[0]) if liste else None, (d or {}).get("comparison_url") or None, jetzt))
            fertig += 1
            if PAUSE and i < len(todo) - 1:
                time.sleep(PAUSE)
    except Stopp as e:
        state["error"] = str(e)
        log.warning("Angebotsabruf abgebrochen: %s", e)
    except Exception as e:
        state["error"] = f"{type(e).__name__}: {e}"
        log.exception("Angebotsabruf fehlgeschlagen")
    finally:
        if eigen:
            client.close()
        state["running"] = False
        _lock.release()
    return fertig


def fuer(c):
    """Gespeicherte Angebote je Setnummer, für die Wunschliste."""
    aus = {}
    for r in c.execute("SELECT * FROM wish_offers").fetchall():
        try:
            liste = json.loads(r["offers"] or "[]")
        except ValueError:
            liste = []
        for a in liste:
            a["preis"] = rang(a)
        aus[r["set_num"]] = {"top": liste[:2], "anzahl": r["anzahl"] or 0, "link": r["comparison_url"], "stand": r["fetched_at"], "fehler": r["error"]}
    return aus


def info(c):
    r = c.execute("SELECT count(*) AS n, count(bestpreis) AS mit, max(fetched_at) AS zuletzt FROM wish_offers").fetchone()
    return {"aktiv": aktiv(c), "sets": r["n"], "mit": r["mit"], "zuletzt": r["zuletzt"], "offen": len(faellig(c)), "markt": MARKT, **state}


def scheduler():
    """Hintergrundthread: prüft stündlich, ob Sets fällig sind. Jedes Set wird dadurch etwa einmal am Tag gefragt."""
    ev = threading.Event()
    ev.wait(90)
    while True:
        try:
            with db.conn() as c:
                an = aktiv(c)
            if an:
                refresh()
        except Exception:
            log.exception("Angebots-Planer")
        ev.wait(3600)
