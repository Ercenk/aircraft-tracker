"""Aircraft category definitions, precedence and per-sample detail rules.

The tracker owns category precedence. The API, the dashboard fallback and the
OpenAPI ``CategoryId`` enum all follow the order of ``CategoryId`` below.
"""
from enum import Enum

EMERGENCY_SQUAWKS = ("7500", "7600", "7700")
LOW_ALTITUDE_FT = 500
FIREFIGHTING_CATEGORIES = frozenset({"Aerial Firefighter", "Fire Fighting"})
MEDICAL_CATEGORIES = frozenset({"Flying Doctors"})


class CategoryId(str, Enum):
    emergency = "emergency"
    watchlist = "watchlist"
    military = "military"
    police = "police"
    firefighting = "firefighting"
    medical = "medical"
    government = "government"
    notable = "notable"
    rare_type = "rare_type"
    unusual_behaviour = "unusual_behaviour"
    helicopter = "helicopter"
    new = "new"
    regular = "regular"


CATEGORY_LABELS = {
    CategoryId.emergency: "Emergency",
    CategoryId.watchlist: "Watchlist",
    CategoryId.military: "Military",
    CategoryId.police: "Police",
    CategoryId.firefighting: "Firefighting",
    CategoryId.medical: "Medical",
    CategoryId.government: "Government",
    CategoryId.notable: "Notable",
    CategoryId.rare_type: "Rare type",
    CategoryId.unusual_behaviour: "Unusual behaviour",
    CategoryId.helicopter: "Helicopter",
    CategoryId.new: "New",
    CategoryId.regular: "Regular",
}
CATEGORY_DEFINITIONS = [
    {"id": category.value, "label": CATEGORY_LABELS[category], "rank": rank}
    for rank, category in enumerate(CategoryId, start=1)
]
PLANE_ALERT_DERIVED = frozenset({
    CategoryId.military, CategoryId.police, CategoryId.firefighting,
    CategoryId.medical, CategoryId.government,
})


def unique(values) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def sample_details(squawk, emergency, altitude_ft, on_ground) -> tuple[list[str], list[str]]:
    """Return (emergency, unusual) details for one sighting, excluding circling."""
    emergency_details = []
    squawk = (squawk or "").strip()
    if squawk in EMERGENCY_SQUAWKS:
        emergency_details.append(f"squawk_{squawk}")
    emergency = (emergency or "").strip().lower()
    if emergency and emergency != "none":
        emergency_details.append(emergency)
    unusual_details = []
    if not on_ground and isinstance(altitude_ft, (int, float)) and altitude_ft < LOW_ALTITUDE_FT:
        unusual_details.append("very_low_altitude")
    return emergency_details, unusual_details


def derive_categories(facts: dict) -> list[dict]:
    """Build the ordered category list for one aircraft.

    ``facts`` keys: emergency_details, watchlist_notes (one entry per matching
    watchlist row, empty for no note), readsb_military, plane_alert ((cmpg,
    category) or None), rare_type_code, unusual_details, helicopter, new,
    regular.
    """
    found: dict[CategoryId, list[str]] = {}

    def add(category: CategoryId, *details):
        found.setdefault(category, [])
        found[category] = unique([*found[category], *details])

    if facts.get("emergency_details"):
        add(CategoryId.emergency, *facts["emergency_details"])
    if facts.get("watchlist_notes"):
        add(CategoryId.watchlist, *facts["watchlist_notes"])
    if facts.get("readsb_military"):
        add(CategoryId.military, "readsb")

    plane_alert = facts.get("plane_alert")
    if plane_alert is not None:
        cmpg, category = plane_alert
        from_plane_alert = set()
        if cmpg == "Mil":
            add(CategoryId.military, "plane-alert")
            from_plane_alert.add(CategoryId.military)
        if cmpg == "Pol":
            add(CategoryId.police, category)
            from_plane_alert.add(CategoryId.police)
        if category in FIREFIGHTING_CATEGORIES:
            add(CategoryId.firefighting, category)
            from_plane_alert.add(CategoryId.firefighting)
        if category in MEDICAL_CATEGORIES:
            add(CategoryId.medical, category)
            from_plane_alert.add(CategoryId.medical)
        if cmpg == "Gov":
            add(CategoryId.government, category)
            from_plane_alert.add(CategoryId.government)
        if not from_plane_alert & PLANE_ALERT_DERIVED:
            add(CategoryId.notable, category)

    if facts.get("rare_type_code"):
        add(CategoryId.rare_type, facts["rare_type_code"])
    if facts.get("unusual_details"):
        add(CategoryId.unusual_behaviour, *facts["unusual_details"])
    if facts.get("helicopter"):
        add(CategoryId.helicopter)
    if facts.get("new"):
        add(CategoryId.new)
    elif facts.get("regular"):
        add(CategoryId.regular)

    return [
        {"id": category.value, "label": CATEGORY_LABELS[category], "details": found[category]}
        for category in CategoryId
        if category in found
    ]


def encode_watchlist_note(note: str) -> str:
    return note.replace("%", "%25").replace(",", "%2C")


def legacy_reason(categories: list[dict]) -> str | None:
    """Derive the deprecated comma-separated ``interesting_reason`` tokens."""
    tokens = []
    for category in categories:
        identifier, details = category["id"], category["details"]
        if identifier == CategoryId.emergency:
            tokens += [f"emergency_{detail}" for detail in details]
        elif identifier == CategoryId.watchlist:
            tokens += [f"watchlist:{encode_watchlist_note(note)}" for note in details] or ["watchlist"]
        elif identifier == CategoryId.rare_type:
            tokens += [f"rare_type_{detail}" for detail in details]
        elif identifier == CategoryId.unusual_behaviour:
            tokens += details
        else:
            tokens.append(identifier)
    return ",".join(unique(tokens)) or None
