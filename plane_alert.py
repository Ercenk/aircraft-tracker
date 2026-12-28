"""Download, validate and refresh the plane-alert-db list of notable aircraft."""
import asyncio
import csv
import io
import logging
import threading
import time

import requests

import db

PLANE_ALERT_URL = "https://raw.githubusercontent.com/sdr-enthusiasts/plane-alert-db/main/plane-alert-db.csv"
REQUIRED_COLUMNS = ("$ICAO", "#CMPG", "Category")
DOWNLOAD_TIMEOUT = (5, 30)
DOWNLOAD_DEADLINE_SECS = 120
CHUNK_BYTES = 64 * 1024
MAX_BYTES = 20 * 1024 * 1024
MIN_ROWS = 1000
REFRESH_INTERVAL_SECS = 7 * 24 * 3600
RETRY_INTERVAL_SECS = 3600
logger = logging.getLogger("tracker.plane_alert")


def parse_plane_alert(text: str) -> dict[str, tuple[str | None, str | None]]:
    """Map lowercase six-digit hex to (#CMPG, Category); first duplicate wins."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""))
    missing = [column for column in REQUIRED_COLUMNS if column not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"plane-alert CSV is missing required columns: {', '.join(missing)}")

    rows: dict[str, tuple[str | None, str | None]] = {}
    skipped = duplicates = 0
    for row in reader:
        hex_code = (row["$ICAO"] or "").strip().lower()
        if len(hex_code) != 6 or any(char not in "0123456789abcdef" for char in hex_code):
            skipped += 1
            continue
        if hex_code in rows:
            duplicates += 1
            continue
        rows[hex_code] = ((row["#CMPG"] or "").strip() or None, (row["Category"] or "").strip() or None)
    if skipped or duplicates:
        logger.info("plane-alert: skipped %d invalid and %d duplicate rows", skipped, duplicates)
    return rows


def download(etag: str | None, halt: threading.Event) -> tuple[int, bytes | None, str | None]:
    """Fetch the CSV, returning (status, body, etag); status 304 has no body."""
    headers = {"If-None-Match": etag} if etag else {}
    deadline = time.monotonic() + DOWNLOAD_DEADLINE_SECS
    response = requests.get(PLANE_ALERT_URL, headers=headers, timeout=DOWNLOAD_TIMEOUT, stream=True)
    try:
        if response.status_code == 304:
            return 304, None, None
        response.raise_for_status()
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > MAX_BYTES:
            raise ValueError(f"plane-alert download exceeds {MAX_BYTES} bytes")
        body = bytearray()
        for chunk in response.iter_content(CHUNK_BYTES):
            if halt.is_set():
                raise InterruptedError("plane-alert download stopped for shutdown")
            if time.monotonic() > deadline:
                raise TimeoutError(f"plane-alert download exceeded {DOWNLOAD_DEADLINE_SECS}s")
            body += chunk
            if len(body) > MAX_BYTES:
                raise ValueError(f"plane-alert download exceeds {MAX_BYTES} bytes")
        if halt.is_set():
            raise InterruptedError("plane-alert download stopped for shutdown")
        return response.status_code, bytes(body), response.headers.get("ETag")
    finally:
        response.close()


def refresh_once(halt: threading.Event) -> bool:
    """One conditional refresh; keeps the stored copy on any failure."""
    try:
        meta = db.get_plane_alert_meta()
        status, body, etag = download(meta["etag"] if meta else None, halt)
        if status == 304:
            db.touch_plane_alert()
            logger.info("plane-alert list unchanged")
            return True
        rows = parse_plane_alert(body.decode("utf-8"))
        if len(rows) < MIN_ROWS:
            raise ValueError(f"plane-alert list has only {len(rows)} valid rows; expected at least {MIN_ROWS}")
        db.replace_plane_alert(rows, PLANE_ALERT_URL, etag)
        logger.info("plane-alert list updated: %d aircraft", len(rows))
        return True
    except InterruptedError:
        return False
    except Exception as exc:
        logger.warning("plane-alert refresh failed; keeping previous copy: %s", exc)
        return False


async def refresh_loop(stop: asyncio.Event, halt: threading.Event):
    while not stop.is_set():
        succeeded = await asyncio.to_thread(refresh_once, halt)
        try:
            await asyncio.wait_for(
                stop.wait(), timeout=REFRESH_INTERVAL_SECS if succeeded else RETRY_INTERVAL_SECS
            )
        except asyncio.TimeoutError:
            pass
