"""
Local aircraft tracker: logs sightings from readsb, serves current/timeline/
interesting aircraft lists, and enriches with registration/type/photo.

Install:
    pip install fastapi uvicorn requests --break-system-packages

Run:
    uvicorn main:app --host 0.0.0.0 --port 8000

Endpoints:
    GET /aircraft/current              - aircraft currently within radius
    GET /aircraft/timeline             - sighting log (paginated, filterable)
    GET /aircraft/interesting          - aircraft flagged interesting
    GET /aircraft/{hex}/info           - enriched info + photo (cached)
    GET /aircraft/{hex}/history        - all logged sightings for one hex
"""
import asyncio
import math
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

import requests
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

import db
from enrich import get_aircraft_info

# ---- Configure for your setup ----
HOME_LAT = 33.573146
HOME_LON = -117.740151
RADIUS_MILES = 3.0
READSB_URL = "http://localhost/tar1090/data/aircraft.json"
POLL_INTERVAL_SECS = 5

# Squawk codes that are always "interesting"
EMERGENCY_SQUAWKS = {"7500", "7600", "7700"}
LOW_ALTITUDE_FT = 500          # flag anything under this (adjust for your terrain)
RARE_TYPE_MAX_SEEN = 2         # a type is "rare" if seen this many times or fewer, ever
HEADING_HISTORY_LEN = 6        # how many recent headings to keep per hex for circling detection
CIRCLING_HEADING_STD_DEG = 40  # rough std-dev threshold on heading = likely circling

# in-memory recent-heading tracker for circling detection (not persisted - resets on restart)
_heading_history: dict[str, deque] = defaultdict(lambda: deque(maxlen=HEADING_HISTORY_LEN))


def is_circling(hex_code: str, track_deg) -> bool:
    if track_deg is None:
        return False
    hist = _heading_history[hex_code]
    hist.append(track_deg)
    if len(hist) < HEADING_HISTORY_LEN:
        return False
    # circular standard deviation approximation via mean of sin/cos
    import statistics
    sins = [math.sin(math.radians(h)) for h in hist]
    coss = [math.cos(math.radians(h)) for h in hist]
    mean_sin, mean_cos = statistics.mean(sins), statistics.mean(coss)
    r = math.hypot(mean_sin, mean_cos)
    r = min(r, 1.0)
    circ_std_deg = math.degrees(math.sqrt(-2 * math.log(r))) if r > 0 else 180
    return circ_std_deg > CIRCLING_HEADING_STD_DEG


def haversine_miles(lat1, lon1, lat2, lon2):
    R = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def classify_instant(hex_code: str, raw: dict, ac: dict, is_new: bool) -> str | None:
    """Everything decidable at poll time, with no external API call."""
    reasons = []

    squawk = (ac.get("squawk") or "").strip()
    if squawk in EMERGENCY_SQUAWKS:
        reasons.append(f"emergency_squawk_{squawk}")

    # readsb's bundled aircraft DB flags military registrations directly.
    # dbFlags bit 1 (value 1) = military.
    db_flags = raw.get("dbFlags")
    if isinstance(db_flags, int) and db_flags & 1:
        reasons.append("military")

    # ADS-B emitter category: A7 = rotorcraft/helicopter
    if raw.get("category") == "A7":
        reasons.append("helicopter")

    if is_new:
        reasons.append("first_sighting")

    alt = ac.get("altitude_ft")
    if isinstance(alt, (int, float)) and alt < LOW_ALTITUDE_FT:
        reasons.append("very_low_altitude")

    if is_circling(hex_code, ac.get("track_deg")):
        reasons.append("circling")

    watch_note = db.match_watchlist_hex(hex_code)
    if watch_note:
        reasons.append(f"watchlist:{watch_note}")

    return ",".join(reasons) if reasons else None


def classify_after_enrichment(hex_code: str, info: dict):
    """Runs once per newly-seen aircraft, after we've looked up its type/
    registration. Flags rare types and registration-based watchlist hits."""
    type_code = info.get("type_code")
    if type_code:
        seen_count = db.count_type_seen(type_code)
        if seen_count <= RARE_TYPE_MAX_SEEN:
            db.append_interesting_reason(hex_code, f"rare_type_{type_code}")

    registration = info.get("registration")
    note = db.match_watchlist_registration(registration)
    if note:
        db.append_interesting_reason(hex_code, f"watchlist:{note}")


async def poll_loop():
    while True:
        try:
            resp = requests.get(READSB_URL, timeout=3)
            resp.raise_for_status()
            data = resp.json()
            for raw in data.get("aircraft", []):
                lat, lon = raw.get("lat"), raw.get("lon")
                if lat is None or lon is None:
                    continue
                distance = haversine_miles(HOME_LAT, HOME_LON, lat, lon)
                if distance > RADIUS_MILES:
                    continue

                hex_code = raw.get("hex")
                is_new = not db.hex_seen_before(hex_code)

                ac = {
                    "hex": hex_code,
                    "flight": (raw.get("flight") or "").strip() or None,
                    "lat": lat, "lon": lon,
                    "altitude_ft": raw.get("alt_baro") if isinstance(raw.get("alt_baro"), (int, float)) else None,
                    "ground_speed_kt": raw.get("gs"),
                    "track_deg": raw.get("track"),
                    "squawk": raw.get("squawk"),
                }
                reason = classify_instant(hex_code, raw, ac, is_new)
                db.log_sighting(ac, distance, reason)

                if is_new:
                    # Look up registration/type/photo once, then reclassify
                    # for rare-type and registration-based watchlist hits.
                    try:
                        info = get_aircraft_info(hex_code)
                        classify_after_enrichment(hex_code, info)
                    except Exception as e:
                        print(f"[enrich] failed for {hex_code}: {e}")
        except requests.RequestException as e:
            print(f"[poll] could not reach readsb: {e}")
        except Exception as e:
            print(f"[poll] unexpected error: {e}")
        await asyncio.sleep(POLL_INTERVAL_SECS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    task = asyncio.create_task(poll_loop())
    yield
    task.cancel()


app = FastAPI(title="Local Aircraft Tracker", lifespan=lifespan)


@app.get("/aircraft/current")
def current_aircraft():
    """Aircraft seen within the last 2 poll intervals (i.e. currently in range)."""
    cutoff = time.time() - (POLL_INTERVAL_SECS * 2)
    with db.get_conn() as conn:
        rows = conn.execute(
            """SELECT s.* FROM sightings s
               INNER JOIN (
                   SELECT hex, MAX(seen_at) AS max_seen FROM sightings GROUP BY hex
               ) latest ON s.hex = latest.hex AND s.seen_at = latest.max_seen
               WHERE s.seen_at >= ?
               ORDER BY s.distance_miles ASC""",
            (cutoff,),
        ).fetchall()
    return {"count": len(rows), "aircraft": [dict(r) for r in rows]}


@app.get("/aircraft/timeline")
def timeline(
    hex: str | None = Query(None, description="filter to one aircraft"),
    since_hours: float = Query(24, description="how far back to look"),
    limit: int = Query(500, le=5000),
):
    cutoff = time.time() - since_hours * 3600
    query = "SELECT * FROM sightings WHERE seen_at >= ?"
    params: list = [cutoff]
    if hex:
        query += " AND hex = ?"
        params.append(hex.lower())
    query += " ORDER BY seen_at DESC LIMIT ?"
    params.append(limit)
    with db.get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
    return {"count": len(rows), "sightings": [dict(r) for r in rows]}


@app.get("/aircraft/interesting")
def interesting_aircraft(since_hours: float = Query(24 * 7, description="lookback window")):
    cutoff = time.time() - since_hours * 3600
    with db.get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM aircraft_log
               WHERE is_interesting = 1 AND last_seen >= ?
               ORDER BY last_seen DESC""",
            (cutoff,),
        ).fetchall()
    return {"count": len(rows), "aircraft": [dict(r) for r in rows]}


@app.get("/aircraft/{hex_code}/info")
def aircraft_info(hex_code: str):
    info = get_aircraft_info(hex_code)
    if not info or (info.get("lookup_failed") and not info.get("registration")):
        raise HTTPException(status_code=404, detail="No info found for this aircraft")
    return info


@app.get("/aircraft/{hex_code}/history")
def aircraft_history(hex_code: str, limit: int = Query(1000, le=10000)):
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM sightings WHERE hex = ? ORDER BY seen_at ASC LIMIT ?",
            (hex_code.lower(), limit),
        ).fetchall()
        log_row = conn.execute("SELECT * FROM aircraft_log WHERE hex = ?", (hex_code.lower(),)).fetchone()
    if not rows:
        raise HTTPException(status_code=404, detail="No sightings logged for this aircraft")
    return {
        "hex": hex_code.lower(),
        "summary": dict(log_row) if log_row else None,
        "sightings": [dict(r) for r in rows],
    }


class WatchlistEntry(BaseModel):
    hex: str | None = None
    registration: str | None = None
    note: str | None = None


@app.post("/watchlist")
def add_to_watchlist(entry: WatchlistEntry):
    if not entry.hex and not entry.registration:
        raise HTTPException(status_code=400, detail="Provide hex and/or registration")
    db.add_watchlist(entry.hex, entry.registration, entry.note)
    return {"status": "added", "entry": entry}


@app.get("/watchlist")
def list_watchlist():
    return {"watchlist": db.get_watchlist()}


@app.delete("/watchlist/{entry_id}")
def delete_from_watchlist(entry_id: int):
    db.remove_watchlist(entry_id)
    return {"status": "deleted", "id": entry_id}


@app.get("/health")
def health():
    return {"status": "ok"}