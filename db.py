"""SQLite schema + helpers for the local aircraft tracker."""
import json
import sqlite3
import time
from contextlib import contextmanager

from categories import EMERGENCY_SQUAWKS, LOW_ALTITUDE_FT, sample_details, unique

DB_PATH = "aircraft.db"
SCHEMA_VERSION = 2
VISIT_GAP_SECONDS = 15 * 60
CATEGORY_WINDOW_SECONDS = 30 * 24 * 3600
REGULAR_VISIT_THRESHOLD = 10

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
    visit_count INTEGER NOT NULL DEFAULT 1,   -- lifetime visits
    last_flight TEXT,
    is_interesting INTEGER NOT NULL DEFAULT 0,  -- legacy, no longer maintained
    interesting_reason TEXT,                    -- legacy, no longer maintained
    latest_visit_id INTEGER,
    readsb_military INTEGER NOT NULL DEFAULT 0,
    is_helicopter INTEGER NOT NULL DEFAULT 0,
    rare_type_code TEXT,
    registration TEXT                           -- latest readsb registration (r)
);

-- One row per continuous stay in range; a gap over VISIT_GAP_SECONDS starts a new one.
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hex TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,        -- last sighting in the visit
    sample_count INTEGER NOT NULL,
    emergency_details TEXT,        -- JSON array
    unusual_details TEXT           -- JSON array
);
CREATE INDEX IF NOT EXISTS idx_visits_hex_started ON visits(hex, started_at);

-- plane-alert-db rows keyed by lowercase ICAO hex (last good download).
CREATE TABLE IF NOT EXISTS plane_alert (
    hex TEXT PRIMARY KEY,
    cmpg TEXT,
    category TEXT
);
CREATE TABLE IF NOT EXISTS plane_alert_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    source_url TEXT NOT NULL,
    etag TEXT,
    fetched_at REAL NOT NULL,
    row_count INTEGER NOT NULL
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
        if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            migrate_to_visits(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


LOG_COLUMNS = (
    ("visit_count", "INTEGER NOT NULL DEFAULT 1"),
    ("latest_visit_id", "INTEGER"),
    ("readsb_military", "INTEGER NOT NULL DEFAULT 0"),
    ("is_helicopter", "INTEGER NOT NULL DEFAULT 0"),
    ("rare_type_code", "TEXT"),
    ("registration", "TEXT"),
)

NUMBERED_SIGHTINGS = """
    WITH flagged AS (
        SELECT id, hex, seen_at, squawk, emergency, altitude_ft, on_ground,
               CASE WHEN LAG(seen_at) OVER w IS NULL OR seen_at - LAG(seen_at) OVER w > ?
                    THEN 1 ELSE 0 END AS starts
        FROM sightings
        WINDOW w AS (PARTITION BY hex ORDER BY seen_at, id)
    ), numbered AS (
        SELECT *, SUM(starts) OVER (
            PARTITION BY hex ORDER BY seen_at, id ROWS UNBOUNDED PRECEDING
        ) AS visit_no
        FROM flagged
    )
"""


def migrate_to_visits(conn: sqlite3.Connection):
    """One-time backfill of visits and airframe facts; runs inside init_db's transaction."""
    log_columns = {row["name"] for row in conn.execute("PRAGMA table_info(aircraft_log)")}
    # Before visit_count existed, raw watchlist notes (possibly with commas) were appended last.
    raw_trailing_notes = "visit_count" not in log_columns
    for name, ddl in LOG_COLUMNS:
        if name not in log_columns:
            conn.execute(f"ALTER TABLE aircraft_log ADD COLUMN {name} {ddl}")

    conn.execute("DELETE FROM visits")
    details: dict[tuple[str, int], tuple[list[str], list[str]]] = {}
    squawks = ",".join("?" * len(EMERGENCY_SQUAWKS))
    for row in conn.execute(
        NUMBERED_SIGHTINGS + f"""
        SELECT hex, visit_no, squawk, emergency, altitude_ft, on_ground FROM numbered
        WHERE TRIM(squawk) IN ({squawks})
           OR LOWER(TRIM(COALESCE(emergency, ''))) NOT IN ('', 'none')
           OR (on_ground = 0 AND altitude_ft < ?)
        ORDER BY hex, seen_at, id""",
        (VISIT_GAP_SECONDS, *EMERGENCY_SQUAWKS, LOW_ALTITUDE_FT),
    ):
        emergency, unusual = sample_details(
            row["squawk"], row["emergency"], row["altitude_ft"], row["on_ground"]
        )
        found = details.setdefault((row["hex"], row["visit_no"]), ([], []))
        found[0].extend(emergency)
        found[1].extend(unusual)

    visits = conn.execute(
        NUMBERED_SIGHTINGS + """
        SELECT hex, visit_no, MIN(seen_at) AS started_at, MAX(seen_at) AS ended_at,
               COUNT(*) AS sample_count
        FROM numbered GROUP BY hex, visit_no ORDER BY hex, visit_no""",
        (VISIT_GAP_SECONDS,),
    ).fetchall()
    for visit in visits:
        emergency, unusual = details.get((visit["hex"], visit["visit_no"]), ([], []))
        conn.execute(
            """INSERT INTO visits
               (hex, started_at, ended_at, sample_count, emergency_details, unusual_details)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (visit["hex"], visit["started_at"], visit["ended_at"], visit["sample_count"],
             json.dumps(unique(emergency)), json.dumps(unique(unusual))),
        )
    # Summaries whose sightings are gone get one synthetic visit.
    conn.execute(
        """INSERT INTO visits
           (hex, started_at, ended_at, sample_count, emergency_details, unusual_details)
           SELECT hex, first_seen, last_seen, times_seen, '[]', '[]' FROM aircraft_log al
           WHERE NOT EXISTS (SELECT 1 FROM visits v WHERE v.hex = al.hex)
           ORDER BY hex"""
    )
    conn.execute(
        """UPDATE aircraft_log SET
               visit_count = (SELECT COUNT(*) FROM visits v WHERE v.hex = aircraft_log.hex),
               latest_visit_id = (SELECT MAX(id) FROM visits v WHERE v.hex = aircraft_log.hex)"""
    )

    for row in conn.execute(
        "SELECT hex, latest_visit_id, interesting_reason FROM aircraft_log "
        "WHERE interesting_reason IS NOT NULL"
    ).fetchall():
        text = row["interesting_reason"]
        if raw_trailing_notes:
            text = ("," + text).partition(",watchlist:")[0]
        tokens = [token for token in text.split(",") if token and not token.startswith("watchlist")]
        rare = next((t[len("rare_type_"):] for t in tokens if t.startswith("rare_type_")), None)
        conn.execute(
            """UPDATE aircraft_log SET readsb_military = ?, is_helicopter = ?,
                   rare_type_code = COALESCE(rare_type_code, ?)
               WHERE hex = ?""",
            ("military" in tokens, "helicopter" in tokens, rare or None, row["hex"]),
        )
        if "circling" in tokens:
            visit = conn.execute(
                "SELECT unusual_details FROM visits WHERE id = ?", (row["latest_visit_id"],)
            ).fetchone()
            unusual = unique([*json.loads(visit["unusual_details"] or "[]"), "circling"])
            conn.execute(
                "UPDATE visits SET unusual_details = ? WHERE id = ?",
                (json.dumps(unusual), row["latest_visit_id"]),
            )


def get_first_seen(hex_code: str) -> float | None:
    with get_conn() as conn:
        row = conn.execute("SELECT first_seen FROM aircraft_log WHERE hex = ?", (hex_code,)).fetchone()
        return row["first_seen"] if row else None


def log_sighting(ac: dict, distance_miles: float, observation: dict | None = None):
    """Store one sighting and fold it into the aircraft's current visit.

    ``observation`` keys (all optional): emergency and unusual detail lists,
    military and helicopter flags, and the readsb registration.
    """
    observation = observation or {}
    registration = observation.get("registration")
    registration = registration.strip().upper() or None if isinstance(registration, str) else None
    military = bool(observation.get("military"))
    helicopter = bool(observation.get("helicopter"))
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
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
            """SELECT al.visit_count, v.id AS visit_id, v.ended_at,
                      v.emergency_details, v.unusual_details
               FROM aircraft_log al LEFT JOIN visits v ON v.id = al.latest_visit_id
               WHERE al.hex = ?""",
            (ac["hex"],),
        ).fetchone()
        emergency = unique(observation.get("emergency") or [])
        unusual = unique(observation.get("unusual") or [])
        if existing and existing["visit_id"] is not None and now - existing["ended_at"] <= VISIT_GAP_SECONDS:
            visit_id, visit_count = existing["visit_id"], existing["visit_count"]
            conn.execute(
                """UPDATE visits SET ended_at = ?, sample_count = sample_count + 1,
                       emergency_details = ?, unusual_details = ?
                   WHERE id = ?""",
                (now,
                 json.dumps(unique([*json.loads(existing["emergency_details"] or "[]"), *emergency])),
                 json.dumps(unique([*json.loads(existing["unusual_details"] or "[]"), *unusual])),
                 visit_id),
            )
        else:
            visit_id = conn.execute(
                """INSERT INTO visits
                   (hex, started_at, ended_at, sample_count, emergency_details, unusual_details)
                   VALUES (?, ?, ?, 1, ?, ?)""",
                (ac["hex"], now, now, json.dumps(emergency), json.dumps(unusual)),
            ).lastrowid
            visit_count = existing["visit_count"] + 1 if existing else 1
        if existing:
            conn.execute(
                """UPDATE aircraft_log
                   SET last_seen = ?, times_seen = times_seen + 1, last_flight = ?,
                       visit_count = ?, latest_visit_id = ?,
                       readsb_military = MAX(readsb_military, ?),
                       is_helicopter = MAX(is_helicopter, ?),
                       registration = COALESCE(?, registration)
                   WHERE hex = ?""",
                (now, ac.get("flight"), visit_count, visit_id, military, helicopter,
                 registration, ac["hex"]),
            )
        else:
            conn.execute(
                """INSERT INTO aircraft_log
                   (hex, first_seen, last_seen, last_flight, visit_count, latest_visit_id,
                    readsb_military, is_helicopter, registration)
                   VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (ac["hex"], now, now, ac.get("flight"), visit_id, military, helicopter, registration),
            )


def set_rare_type(hex_code: str, type_code: str):
    """Record the first rare type found for an airframe; later calls keep it."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE aircraft_log SET rare_type_code = ? WHERE hex = ? AND rare_type_code IS NULL",
            (type_code, hex_code),
        )


FACTS_SQL = """
SELECT al.hex, al.readsb_military, al.is_helicopter, al.rare_type_code,
       al.registration AS readsb_registration, am.registration AS meta_registration,
       v.emergency_details, v.unusual_details,
       pa.hex AS plane_alert_hex, pa.cmpg AS plane_alert_cmpg, pa.category AS plane_alert_category,
       v.id IS NOT NULL AND NOT EXISTS (
           SELECT 1 FROM visits p
           WHERE p.hex = al.hex AND p.id != v.id AND p.ended_at > v.started_at - ?
       ) AS is_new,
       (SELECT COUNT(*) FROM visits p
        WHERE p.hex = al.hex AND p.started_at > v.started_at - ? AND p.started_at <= v.started_at
       ) AS regular_visits,
       (SELECT COUNT(*) FROM visits p WHERE p.hex = al.hex AND p.started_at > ?) AS visits_30d
FROM aircraft_log al
LEFT JOIN visits v ON v.id = al.latest_visit_id
LEFT JOIN aircraft_meta am ON am.hex = al.hex
LEFT JOIN plane_alert pa ON pa.hex = al.hex
WHERE {where}
"""


def category_facts(conn: sqlite3.Connection, where: str, params, now: float) -> dict[str, dict]:
    """Facts for ``categories.derive_categories`` plus ``visits_30d``, keyed by hex."""
    window = CATEGORY_WINDOW_SECONDS
    watchlist = conn.execute("SELECT hex, registration, note FROM watchlist ORDER BY id").fetchall()
    facts = {}
    for row in conn.execute(FACTS_SQL.format(where=where), (window, window, now - window, *params)):
        registrations = {
            value.upper() for value in (row["readsb_registration"], row["meta_registration"]) if value
        }
        facts[row["hex"]] = {
            "emergency_details": json.loads(row["emergency_details"] or "[]"),
            "watchlist_notes": [
                entry["note"] or "" for entry in watchlist
                if (entry["hex"] and entry["hex"] == row["hex"])
                or (entry["registration"] and entry["registration"] in registrations)
            ],
            "readsb_military": bool(row["readsb_military"]),
            "plane_alert": (
                (row["plane_alert_cmpg"], row["plane_alert_category"])
                if row["plane_alert_hex"] is not None else None
            ),
            "rare_type_code": row["rare_type_code"],
            "unusual_details": json.loads(row["unusual_details"] or "[]"),
            "helicopter": bool(row["is_helicopter"]),
            "new": bool(row["is_new"]),
            "regular": row["regular_visits"] >= REGULAR_VISIT_THRESHOLD,
            "visits_30d": row["visits_30d"],
        }
    return facts


def get_plane_alert_meta() -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM plane_alert_meta WHERE id = 1").fetchone()
        return dict(row) if row else None


def touch_plane_alert():
    with get_conn() as conn:
        conn.execute("UPDATE plane_alert_meta SET fetched_at = ? WHERE id = 1", (time.time(),))


def replace_plane_alert(rows: dict[str, tuple[str | None, str | None]], source_url: str, etag: str | None):
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM plane_alert")
        conn.executemany(
            "INSERT INTO plane_alert (hex, cmpg, category) VALUES (?, ?, ?)",
            ((hex_code, cmpg, category) for hex_code, (cmpg, category) in rows.items()),
        )
        conn.execute(
            """INSERT OR REPLACE INTO plane_alert_meta (id, source_url, etag, fetched_at, row_count)
               VALUES (1, ?, ?, ?, ?)""",
            (source_url, etag, time.time(), len(rows)),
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