-- BrickVault – Schema (SQLite). Idempotent: wird bei jedem Start ausgeführt.

CREATE TABLE IF NOT EXISTS settings (key text PRIMARY KEY, value text NOT NULL);

CREATE TABLE IF NOT EXISTS collections (
  id integer PRIMARY KEY AUTOINCREMENT, slug text UNIQUE NOT NULL, name text NOT NULL, sort int NOT NULL DEFAULT 0);
-- Startsammlungen nur in einer leeren Datenbank anlegen, sonst kämen gelöschte beim Neustart zurück
INSERT INTO collections (slug, name, sort)
SELECT 'home', 'Home/Verkauf', 1 WHERE NOT EXISTS (SELECT 1 FROM collections)
UNION ALL SELECT 'konvolut', 'Konvolut', 2 WHERE NOT EXISTS (SELECT 1 FROM collections)
UNION ALL SELECT 'sammlung', 'Sammlung', 3 WHERE NOT EXISTS (SELECT 1 FROM collections);

-- Stammdaten zu Sets, die besessen oder gewünscht werden (auch Nicht-LEGO)
CREATE TABLE IF NOT EXISTS sets_meta (
  set_num text PRIMARY KEY,
  number text NOT NULL,
  name text NOT NULL,
  year int, theme_id int, theme_name text,
  num_parts int, image text, url text,
  brand text NOT NULL DEFAULT 'LEGO',
  is_custom integer NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS owned_sets (
  id text PRIMARY KEY,
  set_num text NOT NULL REFERENCES sets_meta(set_num),
  collection_id int NOT NULL REFERENCES collections(id),
  confirmed integer NOT NULL DEFAULT 0,
  description text, storage text,
  purchase_date text, purchase_location text, purchase_price real,
  source text NOT NULL DEFAULT 'manuell',
  created_at text NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS owned_sets_set ON owned_sets(set_num);
CREATE INDEX IF NOT EXISTS owned_sets_coll ON owned_sets(collection_id);

CREATE TABLE IF NOT EXISTS figs_meta (
  fig_num text PRIMARY KEY, name text NOT NULL, image text, num_parts int);

CREATE TABLE IF NOT EXISTS owned_minifigs (
  id integer PRIMARY KEY AUTOINCREMENT,
  owned_set_id text NOT NULL REFERENCES owned_sets(id) ON DELETE CASCADE,
  fig_num text NOT NULL REFERENCES figs_meta(fig_num),
  quantity int NOT NULL DEFAULT 1,
  confirmed integer NOT NULL DEFAULT 0,
  UNIQUE (owned_set_id, fig_num));
CREATE INDEX IF NOT EXISTS owned_minifigs_fig ON owned_minifigs(fig_num);

CREATE TABLE IF NOT EXISTS parts_meta (
  part_num text NOT NULL, color_id int NOT NULL,
  name text, color_name text, color_rgb text, transparent integer,
  image text, url text,
  bl_part text, bl_color_id int, bl_color_name text,
  PRIMARY KEY (part_num, color_id));

CREATE TABLE IF NOT EXISTS owned_parts (
  id integer PRIMARY KEY AUTOINCREMENT,
  owned_set_id text NOT NULL REFERENCES owned_sets(id) ON DELETE CASCADE,
  fig_num text,
  part_num text NOT NULL, color_id int NOT NULL,
  spare integer NOT NULL DEFAULT 0,
  quantity int NOT NULL DEFAULT 1,
  element text,
  missing int NOT NULL DEFAULT 0,
  damaged int NOT NULL DEFAULT 0,
  checked integer NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS owned_parts_set ON owned_parts(owned_set_id);
CREATE INDEX IF NOT EXISTS owned_parts_problem ON owned_parts(owned_set_id) WHERE missing > 0 OR damaged > 0;
CREATE INDEX IF NOT EXISTS owned_parts_part ON owned_parts(part_num, color_id) WHERE missing > 0 OR damaged > 0;

CREATE TABLE IF NOT EXISTS statuses (id integer PRIMARY KEY AUTOINCREMENT, name text UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS set_statuses (
  owned_set_id text NOT NULL REFERENCES owned_sets(id) ON DELETE CASCADE,
  status_id int NOT NULL REFERENCES statuses(id) ON DELETE CASCADE,
  PRIMARY KEY (owned_set_id, status_id));
CREATE TABLE IF NOT EXISTS tags (id integer PRIMARY KEY AUTOINCREMENT, name text UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS set_tags (
  owned_set_id text NOT NULL REFERENCES owned_sets(id) ON DELETE CASCADE,
  tag_id int NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY (owned_set_id, tag_id));

CREATE TABLE IF NOT EXISTS wishes (
  id integer PRIMARY KEY AUTOINCREMENT,
  set_num text NOT NULL REFERENCES sets_meta(set_num),
  note text,
  collection_id int REFERENCES collections(id),
  created_at text NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (set_num));

-- Rebrickable-Katalog (aus den öffentlichen CSV-Downloads, kein API-Key nötig), eigene Datei katalog.db
CREATE TABLE IF NOT EXISTS kat.cat_themes (id int PRIMARY KEY, name text, parent_id int);
CREATE TABLE IF NOT EXISTS kat.cat_colors (id int PRIMARY KEY, name text, rgb text, is_trans integer);
CREATE TABLE IF NOT EXISTS kat.cat_parts (part_num text PRIMARY KEY, name text, part_cat_id int, part_material text);
CREATE TABLE IF NOT EXISTS kat.cat_sets (set_num text PRIMARY KEY, name text, year int, theme_id int, num_parts int, img_url text);
CREATE TABLE IF NOT EXISTS kat.cat_minifigs (fig_num text PRIMARY KEY, name text, num_parts int, img_url text);
CREATE TABLE IF NOT EXISTS kat.cat_inventories (id int PRIMARY KEY, version int, set_num text);
CREATE INDEX IF NOT EXISTS kat.cat_inventories_set ON cat_inventories(set_num);
CREATE TABLE IF NOT EXISTS kat.cat_inventory_parts (inventory_id int, part_num text, color_id int, quantity int, is_spare integer, img_url text);
CREATE INDEX IF NOT EXISTS kat.cat_inventory_parts_inv ON cat_inventory_parts(inventory_id);
-- Voraussichtliche Auslaufdaten (EOL) aus einer von der Community gepflegten Liste
CREATE TABLE IF NOT EXISTS kat.cat_retired (number text PRIMARY KEY, name text, retire_date text);
CREATE TABLE IF NOT EXISTS kat.cat_inventory_minifigs (inventory_id int, fig_num text, quantity int);
CREATE INDEX IF NOT EXISTS kat.cat_inventory_minifigs_inv ON cat_inventory_minifigs(inventory_id);
CREATE INDEX IF NOT EXISTS kat.cat_inventory_minifigs_fig ON cat_inventory_minifigs(fig_num);

-- Zustand je Set: Fehlteile zählen nur ohne Ersatzteile. Figur/Set gilt erst als
-- komplett, wenn bestätigt UND nichts fehlt; fehlt etwas, ist es immer unvollständig.
DROP VIEW IF EXISTS v_set_state;
DROP VIEW IF EXISTS v_fig_state;
CREATE VIEW v_fig_state AS
SELECT m.id, m.owned_set_id, m.fig_num, m.quantity, m.confirmed,
       COALESCE(p.missing, 0) AS missing,
       CASE WHEN COALESCE(p.missing, 0) > 0 THEN 'unvollstaendig'
            WHEN m.confirmed THEN 'komplett' ELSE 'offen' END AS state
FROM owned_minifigs m
LEFT JOIN (SELECT owned_set_id, fig_num, sum(missing) AS missing FROM owned_parts
           WHERE missing > 0 AND NOT spare AND fig_num IS NOT NULL GROUP BY 1, 2) p
  ON p.owned_set_id = m.owned_set_id AND p.fig_num = m.fig_num;

CREATE VIEW v_set_state AS
SELECT o.id,
       COALESCE(p.missing, 0) AS missing,
       COALESCE(p.damaged, 0) AS damaged,
       COALESCE(f.figs, 0) AS figs,
       COALESCE(f.figs_incomplete, 0) AS figs_incomplete,
       CASE WHEN COALESCE(p.missing, 0) > 0 THEN 'unvollstaendig'
            WHEN o.confirmed THEN 'komplett' ELSE 'offen' END AS state
FROM owned_sets o
LEFT JOIN (SELECT owned_set_id, sum(missing) FILTER (WHERE NOT spare) AS missing, sum(damaged) AS damaged
           FROM owned_parts WHERE missing > 0 OR damaged > 0 GROUP BY 1) p ON p.owned_set_id = o.id
LEFT JOIN (SELECT owned_set_id, sum(quantity) AS figs, count(*) FILTER (WHERE state = 'unvollstaendig') AS figs_incomplete
           FROM v_fig_state GROUP BY 1) f ON f.owned_set_id = o.id;

-- Verlauf für "Rückgängig": je Änderung der vorherige Zustand als JSON
CREATE TABLE IF NOT EXISTS changes (
  id integer PRIMARY KEY AUTOINCREMENT, at text NOT NULL, owned_set_id text, label text, text text NOT NULL, undo text NOT NULL);
CREATE INDEX IF NOT EXISTS changes_set ON changes(owned_set_id);

-- Marktwerte von BrickLink (Durchschnitt der Verkäufe der letzten 6 Monate)
-- Händlerangebote (Neuware) je Set der Wunschliste; offers: JSON-Liste, günstigstes zuerst
CREATE TABLE IF NOT EXISTS wish_offers (
  set_num text PRIMARY KEY,
  offers text NOT NULL DEFAULT '[]',
  anzahl int,
  bestpreis real,
  comparison_url text,
  fetched_at text,
  error text);

CREATE TABLE IF NOT EXISTS set_prices (
  set_num text PRIMARY KEY, used_sold real, used_qty integer, new_sold real, new_qty integer,
  currency text, fetched_at text, error text);

-- Für die Suche "wo steckt dieses Teil noch?"
CREATE INDEX IF NOT EXISTS owned_parts_pc ON owned_parts(part_num, color_id);

-- Frei definierbare Felder je Set (lösen die früheren Klick-Status ab)
CREATE TABLE IF NOT EXISTS fields (
  id integer PRIMARY KEY AUTOINCREMENT, name text NOT NULL UNIQUE,
  type text NOT NULL,                       -- auswahl | zahl | text | haken
  guest integer NOT NULL DEFAULT 0,         -- für Gäste sichtbar
  in_table integer NOT NULL DEFAULT 0,      -- eigene Spalte und Filter in der Set-Liste
  sort integer NOT NULL DEFAULT 0,
  system text UNIQUE);                      -- set_status | exemplar: Felder mit eingebauter Bedeutung, nicht löschbar
CREATE TABLE IF NOT EXISTS field_options (
  id integer PRIMARY KEY AUTOINCREMENT, field_id integer NOT NULL REFERENCES fields(id) ON DELETE CASCADE,
  name text NOT NULL, color text NOT NULL DEFAULT '',     -- '' | gut | warn
  sort integer NOT NULL DEFAULT 0,
  confirms integer NOT NULL DEFAULT 0,      -- nur Set-Status: Wert gilt als "geprüft" (Set kann komplett sein)
  standard integer NOT NULL DEFAULT 0,      -- Vorbelegung beim Anlegen
  UNIQUE (field_id, name));
CREATE TABLE IF NOT EXISTS field_values (
  owned_set_id text NOT NULL REFERENCES owned_sets(id) ON DELETE CASCADE,
  field_id integer NOT NULL REFERENCES fields(id) ON DELETE CASCADE,
  option_id integer REFERENCES field_options(id) ON DELETE CASCADE,
  num real, text text,
  PRIMARY KEY (owned_set_id, field_id));
CREATE INDEX IF NOT EXISTS field_values_field ON field_values(field_id, option_id);
