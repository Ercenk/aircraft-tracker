"""Look up registration/type/photo for an aircraft, with local caching."""
import logging
import time
from threading import Lock
import requests
from db import get_cached_meta, get_cached_route, save_meta, save_route

CACHE_MAX_AGE_SECS = 30 * 24 * 3600  # 30 days - this data rarely changes
META_FAILURE_CACHE_SECS = 3600
ROUTE_CACHE_MAX_AGE_SECS = 24 * 3600
ROUTE_FAILURE_CACHE_SECS = 3600
LOOKUP_TIMEOUT = (1, 2)
logger = logging.getLogger("tracker.enrich")
_metadata_locks = tuple(Lock() for _ in range(32))

HEXDB_URL = "https://hexdb.io/api/v1/aircraft/{hex}"
PLANESPOTTERS_URL = "https://api.planespotters.net/pub/photos/hex/{hex}"
ADSBDB_ROUTE_URL = "https://api.adsbdb.com/v0/callsign/{callsign}"


def response_object(response: requests.Response) -> dict:
    data = response.json()
    if not isinstance(data, dict):
        raise requests.exceptions.InvalidJSONError("Expected a JSON object")
    return data


def normalize_callsign(callsign: str | None) -> str:
    return "".join(char for char in (callsign or "").upper() if char.isalnum())


def cache_is_fresh(cached: dict | None, success_age: int, failure_age: int) -> bool:
    return cached is not None and time.time() - cached["fetched_at"] < (
        failure_age if cached["lookup_failed"] else success_age
    )


def metadata_lookup_due(cached: dict | None) -> bool:
    return not cache_is_fresh(cached, CACHE_MAX_AGE_SECS, META_FAILURE_CACHE_SECS)


def route_lookup_due(callsign: str) -> bool:
    return not cache_is_fresh(get_cached_route(callsign), ROUTE_CACHE_MAX_AGE_SECS, ROUTE_FAILURE_CACHE_SECS)


def get_aircraft_info(hex_code: str) -> dict:
    """Return enriched info for a hex code, using cache when fresh, else
    fetching from hexdb.io (registration/type) and planespotters.net (photo)."""
    hex_code = hex_code.lower()
    cached = get_cached_meta(hex_code)
    if cached is not None and not metadata_lookup_due(cached):
        return cached
    with _metadata_locks[hash(hex_code) % len(_metadata_locks)]:
        cached = get_cached_meta(hex_code)
        if cached is not None and not metadata_lookup_due(cached):
            return cached
        return fetch_aircraft_info(hex_code)


def fetch_aircraft_info(hex_code: str) -> dict:
    meta = {}
    failed = False

    # --- registration / type / manufacturer / owner ---
    try:
        resp = requests.get(HEXDB_URL.format(hex=hex_code), timeout=LOOKUP_TIMEOUT)
        if resp.status_code != 404:
            resp.raise_for_status()
            data = response_object(resp)
            if "status" not in data:  # hexdb returns {"status":"404",...} on miss
                meta["registration"] = data.get("Registration")
                meta["manufacturer"] = data.get("Manufacturer")
                meta["type_code"] = data.get("ICAOTypeCode")
                meta["type_name"] = data.get("Type")
                meta["owner"] = data.get("RegisteredOwners")
    except requests.RequestException as exc:
        logger.warning("Identification failed for aircraft %s: %s", hex_code, exc)
        failed = True

    # --- photo ---
    try:
        resp = requests.get(PLANESPOTTERS_URL.format(hex=hex_code), timeout=LOOKUP_TIMEOUT)
        if resp.status_code != 404:
            resp.raise_for_status()
            data = response_object(resp)
            photos = data.get("photos") or []
            if photos:
                if not isinstance(photos, list) or not isinstance(photos[0], dict):
                    raise requests.exceptions.InvalidJSONError("Expected a list of photo objects")
                meta["photo_url"] = photos[0].get("thumbnail_large", {}).get("src")
                meta["photo_thumb_url"] = photos[0].get("thumbnail", {}).get("src")
    except requests.RequestException as exc:
        logger.warning("Photo lookup failed for aircraft %s: %s", hex_code, exc)

    if not meta:
        failed = True

    save_meta(hex_code, meta, failed=failed)
    meta["hex"] = hex_code
    meta["lookup_failed"] = failed
    return meta


def get_flight_route(callsign: str | None) -> dict | None:
    callsign = normalize_callsign(callsign)
    if not callsign:
        return None

    cached = get_cached_route(callsign)
    if cached is not None and cache_is_fresh(cached, ROUTE_CACHE_MAX_AGE_SECS, ROUTE_FAILURE_CACHE_SECS):
        if cached["origin"] or cached["destination"]:
            return {"callsign": callsign, "origin": cached["origin"], "destination": cached["destination"]}
        return None

    try:
        resp = requests.get(ADSBDB_ROUTE_URL.format(callsign=callsign), timeout=LOOKUP_TIMEOUT)
        if resp.status_code == 404:
            save_route(callsign, None, None)
            return None
        resp.raise_for_status()
        data = response_object(resp).get("response", {})
        if not isinstance(data, dict):
            raise requests.exceptions.InvalidJSONError("Expected a route response object")
        route = data.get("flightroute")
    except requests.RequestException as exc:
        logger.warning("Route lookup failed for flight %s: %s", callsign, exc)
        save_route(callsign, None, None, failed=True)
        return None

    if not isinstance(route, dict):
        save_route(callsign, None, None)
        return None

    origin = route.get("origin") if isinstance(route.get("origin"), dict) else None
    destination = route.get("destination") if isinstance(route.get("destination"), dict) else None
    save_route(callsign, origin, destination)
    if not origin and not destination:
        return None
    return {
        "callsign": callsign,
        "origin": origin,
        "destination": destination,
    }