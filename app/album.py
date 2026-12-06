"""Anbindung des Minifiguren-Sammelalbums (eigene App, bleibt eigenständig).

Liest nur dessen Bestand über GET /api/state. Die Adresse wird in der Verwaltung eingetragen. Schlüssel dort sind Rebrickable-Setnummern
der einzelnen Sammelfiguren (z. B. "71037-3"); Name, Bild und fig-ID kommen aus dem Katalog.
"""
import json
import os
import time
from urllib.parse import urlparse

import httpx

from . import db

_cache = {"at": 0.0, "state": None, "error": ""}


def config():
    """Adressen des Albums: aus der Verwaltung (Datenbank); ALBUM_URL aus der Umgebung gilt nur noch als Startwert."""
    with db.conn() as c:
        cfg = db.get_setting(c, "album")
    if cfg is None:
        url = os.environ.get("ALBUM_URL", "").rstrip("/")
        cfg = {"url": url, "public_url": os.environ.get("ALBUM_PUBLIC_URL", url).rstrip("/")}
    return cfg


def save(url, public_url):
    """Adressen speichern und sofort prüfen. Gibt den Status zurück."""
    url, public_url = url.strip().rstrip("/"), public_url.strip().rstrip("/")
    for v in (url, public_url):
        if v and not (urlparse(v).scheme in ("http", "https") and urlparse(v).hostname):
            raise ValueError(f"„{v}“ ist keine gültige Adresse (erwartet wird z. B. http://192.168.1.50:3020)")
    with db.conn() as c:
        db.set_setting(c, "album", {"url": url, "public_url": public_url or url})
    _cache.update(at=0.0, state=None, error="")
    return status()


def state():
    """Albumbestand, 5 Minuten zwischengespeichert. None, wenn nicht angebunden/erreichbar."""
    url = config()["url"]
    if not url:
        return None
    if time.time() - _cache["at"] > 300:
        _cache["at"] = time.time()
        try:
            r = httpx.get(f"{url}/api/state", timeout=5)
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, dict) or "owned" not in data:
                raise ValueError("Antwort sieht nicht nach dem Minifiguren-Sammelalbum aus")
            _cache["state"], _cache["error"] = data, ""
        except httpx.HTTPStatusError as e:
            _cache["state"], _cache["error"] = None, f"Unter dieser Adresse antwortet etwas anderes (HTTP {e.response.status_code} auf /api/state)."
        except httpx.TimeoutException:
            _cache["state"], _cache["error"] = None, "Keine Antwort innerhalb von 5 Sekunden."
        except httpx.TransportError:
            _cache["state"], _cache["error"] = None, "Keine Verbindung. Läuft das Album, und stimmen Adresse und Port?"
        except Exception as e:
            _cache["state"], _cache["error"] = None, str(e) or type(e).__name__
    return _cache["state"]


def status():
    cfg = config()
    s = state()
    return {"konfiguriert": bool(cfg["url"]), "url": cfg["url"], "public_url": cfg["public_url"], "fehler": _cache["error"] if cfg["url"] else "",
            "figuren": len((s or {}).get("owned", {})), "wuensche": len((s or {}).get("wish", {}))}


def figures(c):
    """Besessene Albumfiguren mit Katalogdaten: [{key, qty, name, image, fig_num}]"""
    s = state()
    owned = (s or {}).get("owned", {})
    if not owned:
        return []
    keys = list(owned)
    rows = c.execute(
        "SELECT k.value AS key, s.name, s.img_url AS image, fm.fig_num, fm.name AS fig_name, fm.img_url AS fig_image "
        "FROM json_each(%s) AS k LEFT JOIN cat_sets s ON s.set_num = k.value "
        "LEFT JOIN cat_minifigs fm ON fm.fig_num = (SELECT im.fig_num FROM cat_inventories i JOIN cat_inventory_minifigs im ON im.inventory_id = i.id "
        "                                          WHERE i.set_num = k.value ORDER BY i.version DESC LIMIT 1) ORDER BY k.value", (json.dumps(keys),)).fetchall()
    return [{"key": r["key"], "qty": int(owned[r["key"]]), "name": r["name"] or r["fig_name"] or r["key"],
             "image": r["fig_image"] or r["image"], "fig_num": r["fig_num"]} for r in rows]
