"""SQLite schema + helpers for the local aircraft tracker."""
import json
import sqlite3
import time
from contextlib import contextmanager

DB_PATH = "aircraft.db"

SCHEMA = """
-- Every sighting we log (one row per aircraft per poll interval it's in range)
CREATE TABLE IF NOT EXISTS sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hex TEXT NOT NULL,
    flight TEXT,
    lat REAL,
    lon REAL,
    altitude_ft REAL,
    on_ground INTEGER NOT NULL DEFAULT 0,
    ground_speed_kt REAL,
    track_deg REAL,
    squawk TEXT,
    emergency TEXT,
    distance_miles REAL,
    seen_at REAL NOT NULL   -- unix timestamp
);
CREATE INDEX IF NOT EXISTS idx_sightings_hex ON sightings(hex);
CREATE INDEX IF NOT EXISTS idx_sightings_seen_at ON sightings(seen_at);

-- One row per aircraft we've ever seen, with first/last seen + aggregate stats
CREATE TABLE IF NOT EXISTS aircraft_log (
    hex TEXT PRIMARY KEY,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    times_seen INTEGER NOT NULL DEFAULT 1,
    last_flight TEXT,
    is_interesting INTEGER NOT NULL DEFAULT 0,
    interesting_reason TEXT
);

-- Cached enrichment data (registration, type, manufacturer, photo) so we
-- don't hit external APIs repeatedly for the same hex code.
CREATE TABLE IF NOT EXISTS aircraft_meta (
    hex TEXT PRIMARY KEY,
    registration TEXT,
    manufacturer TEXT,
    type_code TEXT,
    type_name TEXT,
    owner TEXT,
    photo_url TEXT,
    photo_thumb_url TEXT,
    fetched_at REAL NOT NULL,
    lookup_failed INTEGER NOT NULL DEFAULT 0
);

-- Cached origin/destination data keyed by the flight callsign.
CREATE TABLE IF NOT EXISTS flight_routes (
    callsign TEXT PRIMARY KEY,
    origin_json TEXT,
    destination_json TEXT,
    fetched_at REAL NOT NULL,
    lookup_failed INTEGER NOT NULL DEFAULT 0
);

-- Aircraft you want always flagged as interesting, by hex or registration
CREATE TABLE IF NOT EXISTS watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hex TEXT,
    registration TEXT,
    note TEXT,
    added_at REAL NOT NULL
);
"""


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        sighting_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(sightings)").fetchall()
        }
        if "on_ground" not in sighting_columns:
            conn.execute(
                "ALTER TABLE sightings ADD COLUMN on_ground INTEGER NOT NULL DEFAULT 0"
            )
        if "emergency" not in sighting_columns:
            conn.execute("ALTER TABLE sightings ADD COLUMN emergency TEXT")
        conn.execute(
            """UPDATE aircraft_log
               SET is_interesting = CASE
                       WHEN times_seen = 1 OR times_seen > 30 THEN 1
                       ELSE 0
                   END,
                   interesting_reason = CASE
                       WHEN times_seen = 1 THEN 'first_time'
                       WHEN times_seen > 30 THEN 'many_times'
                       ELSE NULL
                   END"""
        )


def hex_seen_before(hex_code: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT 1 FROM aircraft_log WHERE hex = ?", (hex_code,)).fetchone()
        return row is not None


def log_sighting(ac: dict, distance_miles: float, interesting_reason: str | None):
    now = time.time()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO sightings
               (hex, flight, lat, lon, altitude_ft, on_ground, ground_speed_kt,
                track_deg, squawk, emergency, distance_miles, seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ac["hex"], ac.get("flight"), ac.get("lat"), ac.get("lon"),
             ac.get("altitude_ft"), int(ac.get("on_ground", False)),
             ac.get("ground_speed_kt"), ac.get("track_deg"), ac.get("squawk"),
             ac.get("emergency"), distance_miles, now),
        )
        existing = conn.execute("SELECT hex FROM aircraft_log WHERE hex = ?", (ac["hex"],)).fetchone()
        if existing:
            conn.execute(
                """UPDATE aircraft_log
                   SET last_seen = ?, times_seen = times_seen + 1, last_flight = ?,
                       is_interesting = CASE WHEN times_seen + 1 > 30 THEN 1 ELSE 0 END,
                       interesting_reason = CASE
                           WHEN times_seen + 1 > 30 THEN 'many_times'
                           ELSE NULL
                       END
                   WHERE hex = ?""",
                (now, ac.get("flight"), ac["hex"]),
            )
        else:
            conn.execute(
                """INSERT INTO aircraft_log (hex, first_seen, last_seen, last_flight, is_interesting, interesting_reason)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                     (ac["hex"], now, now, ac.get("flight"), True, "first_time"),
            )


def append_interesting_reason(hex_code: str, reason: str):
    """Add a reason discovered after the fact (e.g. from enrichment: rare
    type, registration-based watchlist match) without clobbering an
    existing reason found at poll time."""
    with get_conn() as conn:
        row = conn.execute("SELECT interesting_reason FROM aircraft_log WHERE hex = ?", (hex_code,)).fetchone()
        if not row:
            return
        existing = row["interesting_reason"]
        combined = f"{existing},{reason}" if existing and reason not in existing else (existing or reason)
        conn.execute(
            "UPDATE aircraft_log SET is_interesting = 1, interesting_reason = ? WHERE hex = ?",
            (combined, hex_code),
        )


def count_type_seen(type_code: str) -> int:
    """How many distinct aircraft with this type code have ever been logged."""
    if not type_code:
        return 0
    with get_conn() as conn:
        row = conn.execute(
            """SELECT COUNT(DISTINCT al.hex) AS n
               FROM aircraft_log al JOIN aircraft_meta am ON al.hex = am.hex
               WHERE am.type_code = ?""",
            (type_code,),
        ).fetchone()
        return row["n"] if row else 0


def add_watchlist(hex_code: str | None, registration: str | None, note: str | None):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO watchlist (hex, registration, note, added_at) VALUES (?, ?, ?, ?)",
            (hex_code.lower() if hex_code else None,
             registration.upper() if registration else None,
             note, time.time()),
        )


def remove_watchlist(entry_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM watchlist WHERE id = ?", (entry_id,))


def get_watchlist() -> list:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM watchlist ORDER BY added_at DESC").fetchall()
        return [dict(r) for r in rows]


def match_watchlist_hex(hex_code: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT note FROM watchlist WHERE hex = ?", (hex_code,)).fetchone()
        return row["note"] if row else None


def match_watchlist_registration(registration: str) -> str | None:
    if not registration:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT note FROM watchlist WHERE registration = ?", (registration.upper(),)
        ).fetchone()
        return row["note"] if row else None


def get_cached_meta(hex_code: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM aircraft_meta WHERE hex = ?", (hex_code,)).fetchone()
        return dict(row) if row else None


def save_meta(hex_code: str, meta: dict, failed: bool = False):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO aircraft_meta
               (hex, registration, manufacturer, type_code, type_name, owner, photo_url, photo_thumb_url, fetched_at, lookup_failed)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(hex) DO UPDATE SET
                 registration=excluded.registration, manufacturer=excluded.manufacturer,
                 type_code=excluded.type_code, type_name=excluded.type_name, owner=excluded.owner,
                 photo_url=excluded.photo_url, photo_thumb_url=excluded.photo_thumb_url,
                 fetched_at=excluded.fetched_at, lookup_failed=excluded.lookup_failed""",
            (hex_code, meta.get("registration"), meta.get("manufacturer"), meta.get("type_code"),
             meta.get("type_name"), meta.get("owner"), meta.get("photo_url"), meta.get("photo_thumb_url"),
             time.time(), int(failed)),
        )


def get_cached_route(callsign: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM flight_routes WHERE callsign = ?", (callsign,)
        ).fetchone()
    return route_from_row(row) if row else None


def save_route(
    callsign: str,
    origin: dict | None,
    destination: dict | None,
    failed: bool = False,
):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO flight_routes
               (callsign, origin_json, destination_json, fetched_at, lookup_failed)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(callsign) DO UPDATE SET
                 origin_json=excluded.origin_json,
                 destination_json=excluded.destination_json,
                 fetched_at=excluded.fetched_at,
                 lookup_failed=excluded.lookup_failed""",
            (
                callsign,
                json.dumps(origin) if origin else None,
                json.dumps(destination) if destination else None,
                time.time(),
                int(failed),
            ),
        )


def route_from_row(row) -> dict:
    return {
        "callsign": row["callsign"],
        "origin": json.loads(row["origin_json"]) if row["origin_json"] else None,
        "destination": json.loads(row["destination_json"]) if row["destination_json"] else None,
        "fetched_at": row["fetched_at"],
        "lookup_failed": bool(row["lookup_failed"]),
    }


def add_route_to_record(row) -> dict:
    record = dict(row)
    origin_json = record.pop("origin_json", None)
    destination_json = record.pop("destination_json", None)
    if origin_json:
        record["origin"] = json.loads(origin_json)
    if destination_json:
        record["destination"] = json.loads(destination_json)
    return record


def get_latest_route(hex_code: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT fr.*
               FROM sightings s
               JOIN flight_routes fr ON fr.callsign = UPPER(TRIM(s.flight))
               WHERE s.hex = ?
               ORDER BY s.seen_at DESC
               LIMIT 1""",
            (hex_code.lower(),),
        ).fetchone()
    if not row:
        return None
    route = route_from_row(row)
    if not route["origin"] and not route["destination"]:
        return None
    return route