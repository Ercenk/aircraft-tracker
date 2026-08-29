"""Look up registration/type/photo for an aircraft, with local caching."""
import time
import requests
from db import get_cached_meta, save_meta

CACHE_MAX_AGE_SECS = 30 * 24 * 3600  # 30 days - this data rarely changes

HEXDB_URL = "https://hexdb.io/api/v1/aircraft/{hex}"
PLANESPOTTERS_URL = "https://api.planespotters.net/pub/photos/hex/{hex}"


def get_aircraft_info(hex_code: str) -> dict:
    """Return enriched info for a hex code, using cache when fresh, else
    fetching from hexdb.io (registration/type) and planespotters.net (photo)."""
    hex_code = hex_code.lower()
    cached = get_cached_meta(hex_code)
    if cached and (time.time() - cached["fetched_at"]) < CACHE_MAX_AGE_SECS:
        return cached

    meta = {}
    failed = False

    # --- registration / type / manufacturer / owner ---
    try:
        resp = requests.get(HEXDB_URL.format(hex=hex_code), timeout=4)
        if resp.ok:
            data = resp.json()
            if "status" not in data:  # hexdb returns {"status":"404",...} on miss
                meta["registration"] = data.get("Registration")
                meta["manufacturer"] = data.get("Manufacturer")
                meta["type_code"] = data.get("ICAOTypeCode")
                meta["type_name"] = data.get("Type")
                meta["owner"] = data.get("RegisteredOwners")
    except requests.RequestException:
        failed = True

    # --- photo ---
    try:
        resp = requests.get(PLANESPOTTERS_URL.format(hex=hex_code), timeout=4)
        if resp.ok:
            data = resp.json()
            photos = data.get("photos") or []
            if photos:
                meta["photo_url"] = photos[0].get("thumbnail_large", {}).get("src")
                meta["photo_thumb_url"] = photos[0].get("thumbnail", {}).get("src")
    except requests.RequestException:
        pass  # photo is optional, don't mark the whole lookup as failed

    if not meta:
        failed = True

    save_meta(hex_code, meta, failed=failed)
    meta["hex"] = hex_code
    return meta