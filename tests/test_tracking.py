import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

import categories
import db
import main
import plane_alert

DAY = 86_400
WINDOW = 30 * DAY
FIXTURE = Path(__file__).with_name("fixtures") / "plane-alert-sample.csv"
REFRESH_ONCE = plane_alert.refresh_once


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "aircraft.db")
    monkeypatch.setenv("TRACKER_LOG_PATH", str(tmp_path / "logs" / "tracker.log"))
    db.init_db()


def log(monkeypatch, timestamp, hex_code="abc123", **observation):
    with monkeypatch.context() as clock:
        clock.setattr(db.time, "time", lambda: timestamp)
        db.log_sighting({"hex": hex_code}, 1.0, observation or None)


def facts(hex_code, now):
    with db.get_conn() as conn:
        return db.category_facts(conn, "al.hex = ?", (hex_code,), now)[hex_code]


def ids(hex_code, now):
    return [category["id"] for category in categories.derive_categories(facts(hex_code, now))]


def base_facts(**overrides):
    value = {
        "emergency_details": [], "watchlist_notes": [], "readsb_military": False,
        "plane_alert": None, "rare_type_code": None, "unusual_details": [],
        "helicopter": False, "new": False, "regular": False,
    }
    value.update(overrides)
    return value


def feed(*aircraft):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"aircraft": list(aircraft)})


# --- plane-alert parsing -------------------------------------------------

def test_fixture_rows_map_to_pinned_categories():
    rows = plane_alert.parse_plane_alert(FIXTURE.read_text(encoding="utf-8"))
    assert len(rows) == 9
    assert "10166" not in rows
    assert rows["000004"] == ("Mil", "Other Air Forces")

    def derived(hex_code):
        found = categories.derive_categories(base_facts(plane_alert=rows[hex_code]))
        return [(category["id"], category["details"]) for category in found]

    assert derived("000004") == [("military", ["plane-alert"])]
    assert derived("0081a9") == [("police", ["Police Forces"])]
    assert derived("0093ab") == [
        ("firefighting", ["Aerial Firefighter"]), ("government", ["Aerial Firefighter"]),
    ]
    assert derived("4921ab") == [("firefighting", ["Aerial Firefighter"])]
    assert derived("320005") == [("firefighting", ["Fire Fighting"])]
    assert derived("004006") == [("medical", ["Flying Doctors"])]
    assert derived("710022") == [("military", ["plane-alert"]), ("medical", ["Flying Doctors"])]
    assert derived("3821e9") == [("notable", ["Historic"])]
    assert derived("00412d") == [("government", ["Dictator Alert"])]


def test_missing_required_plane_alert_column_rejects_file():
    text = FIXTURE.read_text(encoding="utf-8").replace("#CMPG", "CMPG", 1)
    with pytest.raises(ValueError, match="#CMPG"):
        plane_alert.parse_plane_alert(text)


# --- precedence and details ----------------------------------------------

def test_categories_follow_tracker_precedence_with_details():
    found = categories.derive_categories(base_facts(
        emergency_details=["squawk_7700", "general"],
        watchlist_notes=["", "medical", "medical"],
        readsb_military=True,
        plane_alert=("Civ", "Historic"),
        rare_type_code="B738",
        unusual_details=["circling"],
        helicopter=True,
        new=True,
    ))
    assert [(c["id"], c["label"], c["details"]) for c in found] == [
        ("emergency", "Emergency", ["squawk_7700", "general"]),
        ("watchlist", "Watchlist", ["medical"]),
        ("military", "Military", ["readsb"]),
        ("notable", "Notable", ["Historic"]),
        ("rare_type", "Rare type", ["B738"]),
        ("unusual_behaviour", "Unusual behaviour", ["circling"]),
        ("helicopter", "Helicopter", []),
        ("new", "New", []),
    ]
    assert categories.legacy_reason(found) == (
        "emergency_squawk_7700,emergency_general,watchlist:medical,military,notable,"
        "rare_type_B738,circling,helicopter,new"
    )

    both = categories.derive_categories(base_facts(
        readsb_military=True, plane_alert=("Mil", "Flying Doctors"), regular=True,
    ))
    assert [(c["id"], c["details"]) for c in both] == [
        ("military", ["readsb", "plane-alert"]), ("medical", ["Flying Doctors"]), ("regular", []),
    ]
    assert categories.legacy_reason(both) == "military,medical,regular"


def test_watchlist_without_notes_and_notes_with_commas_keep_legacy_tokens():
    plain = categories.derive_categories(base_facts(watchlist_notes=[""]))
    assert plain == [{"id": "watchlist", "label": "Watchlist", "details": []}]
    assert categories.legacy_reason(plain) == "watchlist"
    noted = categories.derive_categories(base_facts(watchlist_notes=["medical, urgent"]))
    assert noted[0]["details"] == ["medical, urgent"]
    assert categories.legacy_reason(noted) == "watchlist:medical%2C urgent"
    assert categories.legacy_reason([]) is None


def test_category_definitions_are_in_rank_order():
    assert [d["id"] for d in categories.CATEGORY_DEFINITIONS] == [
        "emergency", "watchlist", "military", "police", "firefighting", "medical",
        "government", "notable", "rare_type", "unusual_behaviour", "helicopter", "new", "regular",
    ]
    assert [d["rank"] for d in categories.CATEGORY_DEFINITIONS] == list(range(1, 14))


# --- visits ----------------------------------------------------------------

def test_gap_over_900_seconds_starts_visit_and_resets_visit_details(database, monkeypatch):
    log(monkeypatch, 1000, emergency=["squawk_7700"], unusual=["very_low_altitude"])
    log(monkeypatch, 1900)
    first = facts("abc123", 1900)
    assert first["emergency_details"] == ["squawk_7700"]
    assert first["unusual_details"] == ["very_low_altitude"]
    log(monkeypatch, 2801)

    with db.get_conn() as conn:
        visits = conn.execute(
            "SELECT started_at, ended_at, sample_count FROM visits ORDER BY id"
        ).fetchall()
        row = conn.execute("SELECT * FROM aircraft_log WHERE hex = 'abc123'").fetchone()
    assert [tuple(v) for v in visits] == [(1000, 1900, 2), (2801, 2801, 1)]
    assert (row["visit_count"], row["times_seen"]) == (2, 3)
    latest = facts("abc123", 2801)
    assert latest["emergency_details"] == [] and latest["unusual_details"] == []


def test_new_is_exact_at_30_day_boundary(database, monkeypatch):
    log(monkeypatch, 1000, hex_code="aaaaaa")
    log(monkeypatch, 1000 + WINDOW, hex_code="aaaaaa")
    assert ids("aaaaaa", 1000 + WINDOW) == ["new"]

    log(monkeypatch, 1000, hex_code="bbbbbb")
    log(monkeypatch, 1000 + WINDOW - 1, hex_code="bbbbbb")
    assert ids("bbbbbb", 1000 + WINDOW) == []


def test_regular_needs_exactly_ten_visits_in_window_ending_at_latest_start(database, monkeypatch):
    latest = 100 * DAY
    for hex_code, extra in (("aaaaaa", True), ("cccccc", False)):
        log(monkeypatch, latest - WINDOW, hex_code=hex_code)  # outside: not after the window start
        if extra:
            log(monkeypatch, latest - WINDOW + 1000, hex_code=hex_code)
        for day in range(1, 9):
            log(monkeypatch, latest - WINDOW + day * DAY, hex_code=hex_code)
        log(monkeypatch, latest, hex_code=hex_code)

    assert ids("aaaaaa", latest) == ["regular"]
    assert ids("cccccc", latest) == []


def test_rolling_count_drops_visits_after_30_days(database, monkeypatch):
    start = 10 * DAY
    for index in range(10):
        log(monkeypatch, start + index * 1000)
    latest_start = start + 9000
    assert ids("abc123", latest_start) == ["regular"]

    assert facts("abc123", start + WINDOW - 1)["visits_30d"] == 10
    assert facts("abc123", start + WINDOW)["visits_30d"] == 9
    assert facts("abc123", latest_start + WINDOW)["visits_30d"] == 0
    assert ids("abc123", latest_start + WINDOW) == ["regular"]


# --- airframe facts --------------------------------------------------------

def test_watchlist_matches_hex_readsb_and_cached_registrations(database, monkeypatch):
    db.add_watchlist("abc123", None, None)
    db.add_watchlist(None, "N123", "readsb reg")
    db.add_watchlist(None, "G-ABCD", "meta reg")
    db.add_watchlist(None, "N999", "unrelated")
    log(monkeypatch, 1000, registration="n123")
    db.save_meta("abc123", {"registration": "g-abcd"})
    assert facts("abc123", 1000)["watchlist_notes"] == ["", "readsb reg", "meta reg"]


def test_readsb_military_helicopter_and_rare_type_are_sticky(database, monkeypatch):
    log(monkeypatch, 1000, military=True, helicopter=True)
    main.classify_after_enrichment("abc123", {"type_code": "B738"})
    log(monkeypatch, 5000)
    main.classify_after_enrichment("abc123", {"type_code": "C172"})
    found = facts("abc123", 5000)
    assert (found["readsb_military"], found["helicopter"], found["rare_type_code"]) == (True, True, "B738")


def test_observe_sighting_reports_visit_and_airframe_facts():
    raw = {
        "hex": "abc123", "lat": main.HOME_LAT, "lon": main.HOME_LON, "squawk": "7700",
        "emergency": "general", "dbFlags": 1, "category": "A7", "alt_baro": 300, "r": "n123",
    }
    observation = main.observe_sighting("abc123", raw, main.normalize_readsb_aircraft(raw))
    assert observation == {
        "emergency": ["squawk_7700", "general"], "unusual": ["very_low_altitude"],
        "military": True, "helicopter": True, "registration": "N123",
    }


# --- migration -------------------------------------------------------------

LEGACY_SCHEMA = """
CREATE TABLE sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, hex TEXT NOT NULL, flight TEXT, lat REAL, lon REAL,
    altitude_ft REAL, on_ground INTEGER NOT NULL DEFAULT 0, ground_speed_kt REAL, track_deg REAL,
    squawk TEXT, emergency TEXT, distance_miles REAL, seen_at REAL NOT NULL
);
CREATE TABLE aircraft_log (
    hex TEXT PRIMARY KEY, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
    times_seen INTEGER NOT NULL DEFAULT 1, visit_count INTEGER NOT NULL DEFAULT 1,
    last_flight TEXT, is_interesting INTEGER NOT NULL DEFAULT 0, interesting_reason TEXT
);
"""


def snapshot():
    with db.get_conn() as conn:
        return (
            [tuple(r) for r in conn.execute("SELECT * FROM visits ORDER BY id")],
            [tuple(r) for r in conn.execute("SELECT * FROM aircraft_log ORDER BY hex")],
        )


def test_backfill_migrates_current_schema_once(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "aircraft.db")
    reason = "emergency_squawk_7700,military,helicopter,circling,rare_type_B738,rare_type_C172,watchlist:a%2Cb,first_sighting"
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.executemany(
            "INSERT INTO sightings (hex, squawk, altitude_ft, on_ground, seen_at) VALUES (?, ?, ?, ?, ?)",
            [("abc123", "7700", 5000, 0, 1000), ("abc123", None, 5000, 0, 1005), ("abc123", None, 300, 0, 2000)],
        )
        conn.executemany(
            "INSERT INTO aircraft_log VALUES (?, ?, ?, ?, ?, NULL, 1, ?)",
            [("abc123", 1000, 2000, 3, 2, reason), ("def456", 500, 600, 7, 1, "first_sighting")],
        )

    db.init_db()
    with db.get_conn() as conn:
        visits = [dict(r) for r in conn.execute("SELECT * FROM visits ORDER BY id")]
        log_rows = {r["hex"]: dict(r) for r in conn.execute("SELECT * FROM aircraft_log")}
    assert [(v["hex"], v["started_at"], v["ended_at"], v["sample_count"]) for v in visits] == [
        ("abc123", 1000, 1005, 2), ("abc123", 2000, 2000, 1), ("def456", 500, 600, 7),
    ]
    abc = log_rows["abc123"]
    assert (abc["visit_count"], abc["latest_visit_id"]) == (2, visits[1]["id"])
    assert (abc["readsb_military"], abc["is_helicopter"], abc["rare_type_code"]) == (1, 1, "B738")
    assert (abc["interesting_reason"], abc["is_interesting"]) == (reason, 1)
    assert log_rows["def456"]["latest_visit_id"] == visits[2]["id"]

    assert facts("abc123", 1005)["emergency_details"] == []
    with db.get_conn() as conn:
        first = db.category_facts(conn, "al.hex = ?", ("abc123",), 2000)["abc123"]
    assert first["unusual_details"] == ["very_low_altitude", "circling"]
    assert ids("abc123", 2000) == ["military", "rare_type", "unusual_behaviour", "helicopter"]
    assert ids("def456", 600) == ["new"]

    before = snapshot()
    db.init_db()
    assert snapshot() == before


def test_backfill_keeps_emergency_details_on_their_visit(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "aircraft.db")
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.executemany(
            "INSERT INTO sightings (hex, squawk, emergency, seen_at) VALUES (?, ?, ?, ?)",
            [("abc123", "1200", "none", 1000), ("abc123", "7600", "nordo", 1500)],
        )
        conn.execute("INSERT INTO aircraft_log VALUES ('abc123', 1000, 1500, 2, 1, NULL, 0, NULL)")
    db.init_db()
    assert facts("abc123", 1500)["emergency_details"] == ["squawk_7600", "nordo"]


# --- plane-alert refresh ---------------------------------------------------

def test_failed_or_rejected_refresh_keeps_last_good_copy(database, monkeypatch):
    monkeypatch.setattr(plane_alert, "MIN_ROWS", 5)
    text = FIXTURE.read_bytes()
    responses = iter([
        (200, text, '"v1"'),
        requests.ConnectionError("offline"),
        (200, text.replace(b"#CMPG", b"CMPG", 1), '"v2"'),
        (200, text.splitlines(keepends=True)[0] + text.splitlines(keepends=True)[1], '"v3"'),
        (304, None, None),
    ])
    seen_etags = []

    def download(etag, halt):
        seen_etags.append(etag)
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(plane_alert, "download", download)
    halt = threading.Event()
    assert REFRESH_ONCE(halt) is True
    stored = db.get_plane_alert_meta()
    assert stored["etag"] == '"v1"' and stored["row_count"] == 9
    for _ in range(3):
        assert REFRESH_ONCE(halt) is False
    assert REFRESH_ONCE(halt) is True
    assert seen_etags == [None, '"v1"', '"v1"', '"v1"', '"v1"']
    assert db.get_plane_alert_meta()["row_count"] == 9
    with db.get_conn() as conn:
        assert conn.execute("SELECT cmpg, category FROM plane_alert WHERE hex = '3821e9'").fetchone()[:] == (
            "Civ", "Historic",
        )


class StreamingResponse:
    def __init__(self, chunks, status_code=200, headers=None):
        self.chunks, self.status_code, self.headers = chunks, status_code, headers or {}
        self.closed = False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield from self.chunks

    def close(self):
        self.closed = True


def test_download_aborts_at_size_limit_or_shutdown(monkeypatch):
    monkeypatch.setattr(plane_alert, "MAX_BYTES", 10)
    response = StreamingResponse([b"123456", b"789012"])
    monkeypatch.setattr(plane_alert.requests, "get", lambda *a, **k: response)
    with pytest.raises(ValueError, match="exceeds"):
        plane_alert.download(None, threading.Event())
    assert response.closed

    halt = threading.Event()
    halt.set()
    response = StreamingResponse([b"1"])
    monkeypatch.setattr(plane_alert.requests, "get", lambda *a, **k: response)
    with pytest.raises(InterruptedError):
        plane_alert.download(None, halt)
    assert response.closed


def test_conditional_download_sends_etag_and_returns_not_modified(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append(kwargs)
        return StreamingResponse([], status_code=304)

    monkeypatch.setattr(plane_alert.requests, "get", get)
    assert plane_alert.download('"v1"', threading.Event()) == (304, None, None)
    assert calls[0]["headers"] == {"If-None-Match": '"v1"'}
    assert calls[0]["timeout"] == (5, 30) and calls[0]["stream"] is True


def test_blocked_plane_alert_download_does_not_block_polling_or_api(database, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocked_download(etag, halt):
        entered.set()
        release.wait(5)
        raise requests.ConnectionError("released")

    sample = {"hex": "abc123", "lat": main.HOME_LAT, "lon": main.HOME_LON}
    monkeypatch.setattr(plane_alert, "refresh_once", REFRESH_ONCE)
    monkeypatch.setattr(plane_alert, "download", blocked_download)
    monkeypatch.setattr(main, "POLL_INTERVAL_SECS", 0.01)
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: feed(sample))
    with TestClient(main.app) as client:
        try:
            assert entered.wait(2)
            deadline = time.monotonic() + 2
            count = 0
            while time.monotonic() < deadline and count < 2:
                with db.get_conn() as conn:
                    count = conn.execute("SELECT COUNT(*) FROM sightings").fetchone()[0]
                time.sleep(0.02)
            assert count >= 2
            assert client.get("/health").json() == {"status": "ok"}
        finally:
            release.set()


# --- API contract ----------------------------------------------------------

def test_api_exposes_categories_primary_category_and_rolling_visits(database, monkeypatch):
    now = time.time()
    db.replace_plane_alert({"abc123": ("Civ", "Historic")}, plane_alert.PLANE_ALERT_URL, '"v1"')
    db.add_watchlist("abc123", None, None)
    log(monkeypatch, now, emergency=["squawk_7700"])
    log(monkeypatch, now - 5000, hex_code="fff000")
    log(monkeypatch, now, hex_code="fff000")
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: feed())

    with TestClient(main.app) as client:
        current = {a["hex"]: a for a in client.get("/aircraft/current").json()["aircraft"]}
        interesting = client.get("/aircraft/interesting").json()
        history = client.get("/aircraft/abc123/history").json()
        definitions = client.get("/categories").json()["categories"]

    abc = current["abc123"]
    assert [c["id"] for c in abc["categories"]] == ["emergency", "watchlist", "notable", "new"]
    assert abc["categories"][0] == {"id": "emergency", "label": "Emergency", "details": ["squawk_7700"]}
    assert abc["primary_category"] == "emergency"
    assert abc["visits_30d"] == 1
    assert abc["interesting_reason"] == "emergency_squawk_7700,watchlist,notable,new"

    quiet = current["fff000"]
    assert quiet["categories"] == [] and quiet["primary_category"] is None
    assert quiet["visits_30d"] == 2 and "interesting_reason" not in quiet

    assert [a["hex"] for a in interesting["aircraft"]] == ["abc123"]
    summary = interesting["aircraft"][0]
    assert summary["is_interesting"] is True and summary["primary_category"] == "emergency"
    assert (summary["visits_30d"], summary["visit_count"], summary["times_seen"]) == (1, 1, 1)
    assert history["summary"]["primary_category"] == "emergency"
    assert "categories" not in history["sightings"][0]

    assert definitions[0] == {"id": "emergency", "label": "Emergency", "rank": 1}
    assert [d["id"] for d in definitions] == [d["id"] for d in categories.CATEGORY_DEFINITIONS]


def test_openapi_publishes_ordered_category_enum():
    schemas = main.app.openapi()["components"]["schemas"]
    assert schemas["CategoryId"]["enum"] == [d["id"] for d in categories.CATEGORY_DEFINITIONS]
    for model in ("AircraftSummary", "CurrentSighting"):
        assert {"categories", "primary_category", "visits_30d"} <= set(schemas[model]["required"])
