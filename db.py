"""SQLite schema + helpers for the local aircraft tracker."""
import json
import sqlite3
import time
from contextlib import contextmanager

DB_PATH = "aircraft.db"
VISIT_GAP_SECONDS = 15 * 60
MANY_TIMES_VISIT_THRESHOLD = 10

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
    visit_count INTEGER NOT NULL DEFAULT 1,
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
        conn.execute("BEGIN IMMEDIATE")
        sighting_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(sightings)").fetchall()
        }
        if "on_ground" not in sighting_columns:
            conn.execute(
                "ALTER TABLE sightings ADD COLUMN on_ground INTEGER NOT NULL DEFAULT 0"
            )
        if "emergency" not in sighting_columns:
            conn.execute("ALTER TABLE sightings ADD COLUMN emergency TEXT")
        log_columns = {row["name"] for row in conn.execute("PRAGMA table_info(aircraft_log)")}
        if "visit_count" not in log_columns:
            conn.execute(
                "ALTER TABLE aircraft_log ADD COLUMN visit_count INTEGER NOT NULL DEFAULT 1"
            )
            backfill_visits(conn)


def merge_reasons(*values: str | None) -> dict[str, None]:
    return dict.fromkeys(
        token for value in values if value for token in value.split(",") if token
    )


def watchlist_reason(note: str | None) -> str | None:
    if note is None:
        return None
    if not note:
        return "watchlist"
    return "watchlist:" + note.replace("%", "%25").replace(",", "%2C")


def apply_visit_reasons(reasons: dict[str, None], visit_count: int):
    if visit_count > 1:
        reasons.pop("first_sighting", None)
    if visit_count > MANY_TIMES_VISIT_THRESHOLD:
        reasons["many_times"] = None


def backfill_visits(conn: sqlite3.Connection):
    rows = conn.execute(
        """WITH ordered AS (
               SELECT hex, seen_at,
                      LAG(seen_at) OVER (PARTITION BY hex ORDER BY seen_at) AS previous_seen
               FROM sightings
           ), visits AS (
               SELECT hex, COUNT(*) AS visit_count
               FROM ordered
               WHERE previous_seen IS NULL OR seen_at - previous_seen > ?
               GROUP BY hex
           )
           SELECT al.hex, al.interesting_reason, COALESCE(v.visit_count, 1) AS visit_count
           FROM aircraft_log al LEFT JOIN visits v ON al.hex = v.hex""",
        (VISIT_GAP_SECONDS,),
    ).fetchall()
    for row in rows:
        # The old enrichment path always appended the raw watchlist note last.
        legacy = "," + (row["interesting_reason"] or "")
        flags, separator, note = legacy.partition(",watchlist:")
        reasons = merge_reasons(flags, watchlist_reason(note) if separator else None)
        reasons.pop("first_time", None)
        if row["visit_count"] == 1:
            reasons["first_sighting"] = None
        reasons.pop("many_times", None)
        apply_visit_reasons(reasons, row["visit_count"])
        conn.execute(
            """UPDATE aircraft_log SET visit_count = ?, is_interesting = ?, interesting_reason = ?
               WHERE hex = ?""",
            (row["visit_count"], bool(reasons), ",".join(reasons) or None, row["hex"]),
        )


def get_first_seen(hex_code: str) -> float | None:
    with get_conn() as conn:
        row = conn.execute("SELECT first_seen FROM aircraft_log WHERE hex = ?", (hex_code,)).fetchone()
        return row["first_seen"] if row else None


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
        existing = conn.execute(
            "SELECT last_seen, visit_count, interesting_reason FROM aircraft_log WHERE hex = ?",
            (ac["hex"],),
        ).fetchone()
        if existing:
            visit_count = existing["visit_count"] + (now - existing["last_seen"] > VISIT_GAP_SECONDS)
            reasons = merge_reasons(existing["interesting_reason"], interesting_reason)
            apply_visit_reasons(reasons, visit_count)
            conn.execute(
                """UPDATE aircraft_log
                   SET last_seen = ?, times_seen = times_seen + 1, last_flight = ?,
                       visit_count = ?, is_interesting = ?, interesting_reason = ?
                   WHERE hex = ?""",
                (now, ac.get("flight"), visit_count, bool(reasons), ",".join(reasons) or None, ac["hex"]),
            )
        else:
            reasons = merge_reasons(interesting_reason)
            conn.execute(
                """INSERT INTO aircraft_log (hex, first_seen, last_seen, last_flight, is_interesting, interesting_reason)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (ac["hex"], now, now, ac.get("flight"), bool(reasons), ",".join(reasons) or None),
            )


def append_interesting_reason(hex_code: str, reason: str):
    """Add a reason discovered after the fact (e.g. from enrichment: rare
    type, registration-based watchlist match) without clobbering an
    existing reason found at poll time."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT interesting_reason FROM aircraft_log WHERE hex = ?", (hex_code,)).fetchone()
        if not row:
            return
        reasons = merge_reasons(row["interesting_reason"], reason)
        conn.execute(
            "UPDATE aircraft_log SET is_interesting = ?, interesting_reason = ? WHERE hex = ?",
            (bool(reasons), ",".join(reasons) or None, hex_code),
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
    """Return None on a miss and an empty string for a match without a note."""
    with get_conn() as conn:
        row = conn.execute("SELECT note FROM watchlist WHERE hex = ?", (hex_code,)).fetchone()
        return (row["note"] or "") if row else None


def match_watchlist_registration(registration: str | None) -> str | None:
    if not registration:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT note FROM watchlist WHERE registration = ?", (registration.upper(),)
        ).fetchone()
        return (row["note"] or "") if row else None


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