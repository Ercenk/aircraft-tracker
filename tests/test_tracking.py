import time

import pytest

import db
import main


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "aircraft.db")
    db.init_db()


def summary(hex_code="abc123"):
    with db.get_conn() as conn:
        return dict(conn.execute("SELECT * FROM aircraft_log WHERE hex = ?", (hex_code,)).fetchone())


def sighting(monkeypatch, timestamp, reason=None):
    with monkeypatch.context() as clock:
        clock.setattr(db.time, "time", lambda: timestamp)
        db.log_sighting({"hex": "abc123"}, 1, reason)


def test_poll_and_enrichment_reasons_survive_later_sightings_and_restart(database, monkeypatch):
    sighting(monkeypatch, 1000, "first_sighting,emergency_general")
    db.append_interesting_reason("abc123", "rare_type_B738")
    db.append_interesting_reason("abc123", "watchlist:medical")
    db.append_interesting_reason("abc123", "watchlist")
    sighting(monkeypatch, 1005, "emergency_general,military")
    db.init_db()

    row = summary()
    assert row["is_interesting"] == 1
    assert sorted(row["interesting_reason"].split(",")) == sorted([
        "first_sighting", "emergency_general", "rare_type_B738",
        "watchlist:medical", "watchlist", "military",
    ])


def test_visits_use_strict_gap_and_many_times_threshold(database, monkeypatch):
    sighting(monkeypatch, 1000, "first_sighting")
    for sample in range(1, 40):
        sighting(monkeypatch, 1000 + sample * 5)
    timestamp = 1195 + 900
    sighting(monkeypatch, timestamp)
    row = summary()
    assert (row["times_seen"], row["visit_count"], row["interesting_reason"]) == (41, 1, "first_sighting")

    timestamp += 901
    sighting(monkeypatch, timestamp)
    assert summary()["visit_count"] == 2
    assert summary()["interesting_reason"] is None
    assert summary()["is_interesting"] == 0
    for visit in range(3, 11):
        timestamp += 901
        sighting(monkeypatch, timestamp)
    assert summary()["visit_count"] == 10
    assert summary()["interesting_reason"] is None
    sighting(monkeypatch, timestamp + 901)
    assert summary()["visit_count"] == 11
    assert summary()["interesting_reason"] == "many_times"


def test_legacy_migration_backfills_visits_without_losing_other_reasons(database):
    with db.get_conn() as conn:
        conn.execute("DROP TABLE aircraft_log")
        conn.execute("""CREATE TABLE aircraft_log (
            hex TEXT PRIMARY KEY, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
            times_seen INTEGER NOT NULL DEFAULT 1, last_flight TEXT,
            is_interesting INTEGER NOT NULL DEFAULT 0, interesting_reason TEXT
        )""")
        conn.executemany(
            "INSERT INTO aircraft_log VALUES (?, 1000, ?, ?, NULL, 1, ?)",
            [("abc123", 1900, 2, "first_time,many_times,emergency_general"),
             ("def456", 10010, 11, "first_time,rare_type_B738"),
             ("789abc", 1005, 2, None),
             ("badbee", 1900, 2, "rare_type_B738,watchlist:medical,many_times%")],
        )
        conn.executemany("INSERT INTO sightings(hex, seen_at) VALUES (?, ?)", [
            ("abc123", 1000), ("abc123", 1900),
            ("789abc", 1000), ("789abc", 1005),
            ("badbee", 1000), ("badbee", 1900),
            *(("def456", 1000 + index * 901) for index in range(11)),
        ])

    db.init_db()
    assert summary()["visit_count"] == 1
    assert set(summary()["interesting_reason"].split(",")) == {"first_sighting", "emergency_general"}
    assert summary("def456")["visit_count"] == 11
    assert set(summary("def456")["interesting_reason"].split(",")) == {"rare_type_B738", "many_times"}
    assert summary("789abc")["interesting_reason"] == "first_sighting"
    assert set(summary("badbee")["interesting_reason"].split(",")) == {
        "rare_type_B738", "watchlist:medical%2Cmany_times%25", "first_sighting",
    }
    db.append_interesting_reason("abc123", "helicopter")
    db.init_db()
    assert "helicopter" in summary()["interesting_reason"].split(",")


def test_watchlist_matches_without_notes_and_keeps_note_as_one_token(database):
    db.add_watchlist("abc123", None, None)
    db.add_watchlist(None, "N123", "")
    db.add_watchlist("def456", None, "medical, urgent")
    assert main.classify_instant("abc123", {}, {}, False) == "watchlist"
    assert main.classify_instant("123abc", {}, {}, False) is None
    assert main.classify_instant("def456", {}, {}, False) == "watchlist:medical%2C urgent"

    db.log_sighting({"hex": "123abc"}, 1, None)
    main.classify_after_enrichment("123abc", {"registration": "n123"})
    assert summary("123abc")["interesting_reason"] == "watchlist"


def test_current_exposes_reason_without_adding_it_to_history_sightings(database, monkeypatch):
    sighting(monkeypatch, time.time(), "emergency_general")
    current = main.CurrentAircraftResponse(**main.current_aircraft())
    history = main.AircraftHistoryResponse(**main.aircraft_history("abc123", limit=10))
    assert current.aircraft[0].interesting_reason == "emergency_general"
    assert history.summary.visit_count == 1
    assert history.summary.times_seen == 1
    assert "interesting_reason" not in history.sightings[0].model_dump()
