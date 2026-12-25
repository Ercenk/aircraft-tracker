import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

import db
import enrich
import main


@pytest.fixture
def tracker(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "aircraft.db")
    log = tmp_path / "logs" / "tracker.log"
    monkeypatch.setenv("TRACKER_LOG_PATH", str(log))
    return log


def feed(*aircraft):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"aircraft": list(aircraft)})


def test_health_responds_while_readsb_is_blocked(tracker, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_readsb(*args, **kwargs):
        entered.set()
        release.wait(5)
        finished.set()
        return feed()

    monkeypatch.setattr(main.requests, "get", blocked_readsb)
    with TestClient(main.app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert entered.wait(2)
            response = pool.submit(client.get, "/health").result(timeout=1)
            assert response.json() == {"status": "ok"}
            assert not finished.is_set()
        finally:
            release.set()


def test_new_sightings_are_stored_while_enrichment_is_blocked(tracker, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    sample = {"hex": "abc123", "lat": main.HOME_LAT, "lon": main.HOME_LON}

    def blocked_lookup(hex_code):
        entered.set()
        release.wait(5)
        finished.set()
        return {}

    monkeypatch.setattr(main, "POLL_INTERVAL_SECS", 0.01)
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: feed(sample))
    monkeypatch.setattr(main, "get_aircraft_info", blocked_lookup)
    with TestClient(main.app):
        try:
            assert entered.wait(2)
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                with db.get_conn() as conn:
                    count = conn.execute("SELECT COUNT(*) FROM sightings").fetchone()[0]
                if count >= 2:
                    break
                time.sleep(0.02)
            assert count >= 2
            assert not finished.is_set()
        finally:
            release.set()


@pytest.mark.parametrize(("status", "attempts"), [(None, 2), (429, 2), (503, 2), (404, 1)])
def test_readsb_retries_transient_failures_only(monkeypatch, status, attempts):
    calls = []

    def fetch(*args, timeout):
        calls.append(timeout)
        if status is None:
            raise requests.Timeout("slow feeder")
        response = requests.Response()
        response.status_code = status
        return response

    monkeypatch.setattr(main.requests, "get", fetch)
    with pytest.raises(requests.RequestException):
        main.fetch_readsb()
    assert len(calls) == attempts
    assert all(connect <= 1 and read <= 2 for connect, read in calls)


def test_readsb_recovers_on_its_one_retry(monkeypatch):
    calls = iter([requests.ConnectionError("connection closed"), feed({"hex": "abc123"})])

    def fetch(*args, **kwargs):
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(main.requests, "get", fetch)
    assert main.fetch_readsb() == [{"hex": "abc123"}]


def test_optional_providers_cool_down_after_transport_failures(tracker, monkeypatch):
    db.init_db()
    requests_made = []

    def fail_request(url, *, timeout):
        requests_made.append(url)
        raise requests.Timeout("provider timed out")

    monkeypatch.setattr(enrich.requests, "get", fail_request)
    enrich.get_aircraft_info("abc123")
    count = len(requests_made)
    enrich.get_aircraft_info("ABC123")
    assert len(requests_made) == count

    enrich.get_flight_route(" ABC-1 ")
    assert len(requests_made) == count + 1
    enrich.get_flight_route("abc1")
    assert len(requests_made) == count + 1


def test_expired_metadata_from_before_first_sighting_can_be_queued_again(tracker, monkeypatch):
    db.init_db()
    db.save_meta("abc123", {"registration": "N123"})
    with db.get_conn() as conn:
        conn.execute("UPDATE aircraft_meta SET fetched_at = 1 WHERE hex = 'abc123'")
    sample = {"hex": "abc123", "lat": main.HOME_LAT, "lon": main.HOME_LON}
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: feed(sample))
    assert main.poll_once()[1] == {("metadata", "abc123")}
    assert main.poll_once()[1] == {("metadata", "abc123")}


def test_metadata_lookup_is_shared_by_concurrent_callers(tracker, monkeypatch):
    db.init_db()
    entered = threading.Event()
    release = threading.Event()
    second_started = threading.Event()
    requests_made = []

    def provider_fetch(url, *, timeout):
        requests_made.append(url)
        entered.set()
        release.wait(3)
        return SimpleNamespace(status_code=404)

    def second():
        second_started.set()
        return enrich.get_aircraft_info("ABC123")

    monkeypatch.setattr(enrich.requests, "get", provider_fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(enrich.get_aircraft_info, "abc123")
        try:
            assert entered.wait(1)
            other = pool.submit(second)
            assert second_started.wait(1)
            with pytest.raises(TimeoutError):
                other.result(timeout=0.1)
        finally:
            release.set()
        assert first.result()["hex"] == other.result()["hex"] == "abc123"
    assert len(requests_made) == 2


def test_unusable_log_path_does_not_prevent_api_startup(tracker, monkeypatch, capsys):
    tracker.parent.parent.joinpath("not-a-directory").touch()
    monkeypatch.setenv("TRACKER_LOG_PATH", str(tracker.parent.parent / "not-a-directory" / "tracker.log"))
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: feed())
    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
    assert "File logging unavailable" in capsys.readouterr().err


def test_rotating_file_logs_slow_but_not_fast_requests(tracker, monkeypatch):
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: feed())
    monkeypatch.setattr(main, "SLOW_API_SECONDS", 0.02, raising=False)

    @main.app.get("/test-slow", include_in_schema=False)
    async def slow():
        await asyncio.sleep(0.06)
        return {"ok": True}

    try:
        with TestClient(main.app) as client:
            assert client.get("/health").status_code == 200
            handler = next(
                handler for handler in logging.getLogger("tracker").handlers
                if isinstance(handler, RotatingFileHandler)
            )
            assert handler.maxBytes > 0 and handler.backupCount > 0
            handler.maxBytes = 150
            assert client.get("/test-slow").status_code == 200
            assert client.get("/test-slow").status_code == 200
    finally:
        main.app.router.routes.pop()

    backup = tracker.with_name("tracker.log.1")
    assert backup.is_file()
    text = tracker.read_text() + backup.read_text()
    assert "GET /test-slow" in text
    assert "GET /health" not in text
