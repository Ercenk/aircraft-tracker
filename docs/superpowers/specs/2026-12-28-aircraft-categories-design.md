# Aircraft categories design

Date: 2026-12-28
Status: approved; implemented in the tracker (dashboard in progress)
Repositories: `Ercenk/aircraft-tracker` (owns the API contract) and `Ercenk/aircrafts` (touchscreen dashboard)

## Goal

Replace the binary "Interesting" label and the free-form `interesting_reason`
token string with an ordered list of named categories. The first category is
the aircraft's primary category. An aircraft is interesting exactly when it has
at least one category. The tracker defines the categories and their precedence
once. The dashboard displays them and follows the same order.

## Current state

- `main.py` `classify_instant()` builds comma-separated tokens at poll time:
  `emergency_squawk_<code>`, `emergency_<value>`, `military` (readsb
  `dbFlags & 1`), `helicopter` (emitter category `A7`), `first_sighting`,
  `very_low_altitude` (airborne below 500 ft), `circling`, and
  `watchlist`/`watchlist:<note>` (hex match). `classify_after_enrichment()`
  appends `rare_type_<ICAO type>` (two or fewer distinct logged aircraft of that
  type) and registration watchlist hits.
- `db.py` merges these tokens into `aircraft_log.interesting_reason` and
  maintains `visit_count` (a gap greater than `VISIT_GAP_SECONDS` = 900 starts a
  new visit). It drops `first_sighting` after the first visit and adds
  `many_times` above `MANY_TIMES_VISIT_THRESHOLD` = 10 lifetime visits. It does
  not store visits as rows.
- The OpenAPI schema has `AircraftSummary` (`times_seen`, `visit_count`,
  `is_interesting`, `interesting_reason`) and `CurrentSighting` (a `Sighting`
  plus `interesting_reason`). Responses omit null fields.
- The dashboard's `src/interestingReasons.ts` parses tokens, and
  `REASON_PRIORITY` chooses one pill. `src/useInterestingAutoNav.ts` ranks live
  aircraft with its own `getInterestingScore()`. `AircraftList.tsx` and
  `AircraftDetail.tsx` show an "Interesting" badge. `InterestingAircraftList.tsx`
  and the detail screen show "Times seen".
- readsb now runs with `--db-file`, so `aircraft.json` includes `dbFlags`, `r`
  (registration) and `t` (ICAO type).

## Category definitions

Each category has a stable identifier, a display label, a pill colour, and a
scope. The table order is the precedence order. Rank 1 is highest.

| Rank | Identifier | Label | Pill colour | Applies when | Scope |
|---|---|---|---|---|---|
| 1 | `emergency` | Emergency | red `#b91c1c` | Squawk 7500, 7600 or 7700, or a readsb `emergency` value other than `none`, in any sighting of the latest visit | Latest visit |
| 2 | `watchlist` | Watchlist | blue `#1d4ed8` | A watchlist entry matches the aircraft's hex, or its registration from readsb `r` or cached metadata (compared in uppercase) | Airframe |
| 3 | `military` | Military | amber `#b45309` | readsb `dbFlags & 1` was set in any sighting, or the plane-alert broad tag is `Mil` | Airframe |
| 4 | `police` | Police | indigo `#4338ca` | Plane-alert broad tag is `Pol` | Airframe |
| 5 | `firefighting` | Firefighting | orange `#c2410c` | Plane-alert Category is `Aerial Firefighter` or `Fire Fighting` | Airframe |
| 6 | `medical` | Medical | pink `#be185d` | Plane-alert Category is `Flying Doctors` | Airframe |
| 7 | `government` | Government | teal `#0f766e` | Plane-alert broad tag is `Gov` | Airframe |
| 8 | `notable` | Notable | purple `#7e22ce` | The hex is in plane-alert, but none of ranks 3–7 is derived from plane-alert | Airframe |
| 9 | `rare_type` | Rare type | slate `#475569` | Existing rare-type rule: after the first-sighting enrichment, the type has been logged for two or fewer distinct aircraft | Airframe |
| 10 | `unusual_behaviour` | Unusual behaviour | slate `#475569` | Circling or very low altitude in any sighting of the latest visit | Latest visit |
| 11 | `helicopter` | Helicopter | slate `#475569` | Emitter category `A7` was reported in any sighting | Airframe |
| 12 | `new` | New | grey `#6b7280` | No visit ended within 30 days before the latest visit started | Latest visit |
| 13 | `regular` | Regular | grey `#6b7280` | At least 10 visits in the last 30 days, evaluated when the latest visit starts (the window ending at that start, including the latest visit) | Latest visit |

Pill text is white. Each colour has at least 4.5:1 contrast with white. Rare
type, Unusual behaviour and Helicopter share slate; New and Regular share grey.
The label distinguishes them.

Rules:

- An aircraft has at most one entry per identifier, sorted by rank.
  `primary_category` is the first entry's identifier, or `null` when there are
  no categories.
- One aircraft can match several plane-alert categories. For example, a `Gov`
  row with Category `Aerial Firefighter` produces `firefighting` and
  `government`. A `Mil` row with Category `Flying Doctors` produces `military`
  and `medical`.
- `notable` applies only when plane-alert contributes none of `military`,
  `police`, `firefighting`, `medical` or `government`. A readsb-only military
  flag does not suppress `notable` for a `Civ` plane-alert row.
- `new` and `regular` cannot apply together. Both are evaluated at the start
  of the latest visit: `new` means no other visit falls in the preceding 30
  days, while `regular` needs ten visits there, including the latest one.
- Airframe-scoped categories remain until their source changes. Watchlist and
  plane-alert categories are evaluated when a response is built, so removing a
  watchlist entry or a plane-alert row removes the category. Readsb military,
  helicopter and rare type are sticky flags in `aircraft_log`.
- Visit-scoped categories describe the latest visit and are recalculated when a
  new visit starts. An aircraft absent for 30 days or more becomes `new` again.
  An emergency or unusual behaviour from an earlier visit does not carry over.

### Category details

Each `categories` entry is an object:

```json
{ "id": "watchlist", "label": "Watchlist", "details": ["medical"] }
```

`details` is an ordered array of strings and may be empty. Duplicates are
removed and the first occurrence keeps its position.

| Identifier | `details` content |
|---|---|
| `emergency` | Each distinct trigger in the latest visit, in first-seen order: `squawk_7500`, `squawk_7600`, `squawk_7700`, or the lowercase readsb emergency value (for example `general`) |
| `watchlist` | Each non-empty matching note, in watchlist `id` order. Matches without notes add no detail. Notes are raw text, not percent-encoded |
| `military` | `readsb` when the readsb flag matched and `plane-alert` when the plane-alert tag matched, in that order |
| `police`, `firefighting`, `medical`, `government`, `notable` | The plane-alert `Category` value, for example `Police Forces` or `Historic` |
| `rare_type` | The ICAO type code, for example `B738` |
| `unusual_behaviour` | `circling` and/or `very_low_altitude`, in first-seen order |
| `helicopter`, `new`, `regular` | Empty |

## Plane-alert source

Verified on 2026-12-28 at upstream commit
`bce5843a19c0dfb3217a71462e9e25e3b16dd8a4`:

- URL:
  `https://raw.githubusercontent.com/sdr-enthusiasts/plane-alert-db/main/plane-alert-db.csv`
  (the combined file: 17,671 rows, about 2.5 MB). The per-tag files
  (`plane-alert-mil.csv` and similar) and `*-images.csv` files are not used.
- Header:
  `$ICAO,$Registration,$Operator,$Type,$ICAO Type,#CMPG,$Tag 1,$#Tag 2,$#Tag 3,Category,$#Link`.
  The `$` and `#` prefixes are part of the column names.
- `#CMPG` values: `Mil` (9,906), `Civ` (4,715), `Gov` (2,021) and `Pol` (1,029).
- Firefighting categories: `Aerial Firefighter` (357 rows across Civ, Gov and
  Mil) and `Fire Fighting` (1 Civ row). The second is not listed in
  `plane-alert-categories.csv` but appears in the data.
- Medical category: `Flying Doctors` (841 rows; `$Tag 1` is mostly `Air Ambo`,
  plus `Organ Transport`).
- `$ICAO` values are uppercase hex. Two rows have five characters (`10166` and
  `10177`), and no hex is duplicated.
- Licence: Open Database License 1.0, with contents under the Database Contents
  License. The tracker downloads the data at runtime and does not commit it.
  The README credits the source and licence. The test fixture contains only a
  handful of rows, with attribution.
- The server returns an `ETag` header and `Cache-Control: max-age=300`.

Parsing:

- Read the CSV in UTF-8 and use only `$ICAO`, `#CMPG` and `Category`.
  `Category` is matched by exact case-sensitive string. Missing required
  columns reject the whole file.
- Normalize `$ICAO` to lowercase. Skip rows unless the value is exactly six hex
  digits; values are not padded. Log the number of skipped rows. Skip duplicate
  hexes after the first.
- Unknown `#CMPG` values contribute no broad tag. The row can still produce
  firefighting, medical or notable.
- Reject the download, keep the previous copy, and log a warning when the file
  exceeds 20 MB or has fewer than 1,000 valid rows.

Storage (new tables):

```sql
CREATE TABLE IF NOT EXISTS plane_alert (
    hex TEXT PRIMARY KEY,      -- lowercase, six hex digits
    cmpg TEXT,                 -- Mil, Civ, Gov, Pol, or other raw value
    category TEXT              -- plane-alert Category column
);
CREATE TABLE IF NOT EXISTS plane_alert_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    source_url TEXT NOT NULL,
    etag TEXT,
    fetched_at REAL NOT NULL,  -- last successful download or 304 check
    row_count INTEGER NOT NULL
);
```

Refresh worker:

- Run a separate asyncio task, independent of the poller and the lookup queue.
  Run blocking HTTP and parsing through `asyncio.to_thread()`.
- Start one conditional attempt after startup, using `If-None-Match` with the
  stored ETag. A 304 refreshes `fetched_at` only. After a success, the next
  attempt is seven days later. After a failure, retry hourly until successful.
- Requests use a `(5, 30)` second connect/read timeout and stream the body with
  a 120-second total deadline. Abort when the deadline, size limit or shutdown
  event is reached. Shutdown waits at most until the current chunk read times
  out, not for the whole download.
- Parse and validate before opening a database transaction. Replace the rows in
  one transaction (`DELETE` followed by `executemany`) and update
  `plane_alert_meta`.
- A failed download, rejected file or database error logs a warning and keeps
  the last good copy. If no copy exists, plane-alert categories are absent.
  Polling and the API continue.

## Visits

New table:

```sql
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hex TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,        -- last sighting in the visit
    sample_count INTEGER NOT NULL,
    emergency_details TEXT,        -- JSON array, see Category details
    unusual_details TEXT           -- JSON array
);
CREATE INDEX IF NOT EXISTS idx_visits_hex_started ON visits(hex, started_at);
```

`aircraft_log` gains:

- `latest_visit_id INTEGER`
- `readsb_military INTEGER NOT NULL DEFAULT 0`
- `is_helicopter INTEGER NOT NULL DEFAULT 0`
- `rare_type_code TEXT`
- `registration TEXT`: the latest readsb `r`, uppercase, used for watchlist
  registration matching (added during implementation; storage only)

Poll write, in the existing `log_sighting` transaction:

- If `now - latest visit.ended_at > VISIT_GAP_SECONDS`, or the hex has no
  visit, insert a new visit. Otherwise extend the latest visit's `ended_at`,
  `sample_count` and detail arrays. A gap of exactly 900 seconds extends the
  current visit.
- Merge the sighting's emergency and unusual details into the visit. Set
  `readsb_military` and `is_helicopter` to 1 when observed; neither is ever
  reset.
- Maintain `aircraft_log.visit_count` as the lifetime visit count and
  `latest_visit_id` as the newest visit.
- `classify_after_enrichment()` writes `rare_type_code` instead of appending a
  token. Registration watchlist matching no longer writes anything.

Derived values for an aircraft with latest visit `L`:

- `new`: no other visit of that hex has `ended_at > L.started_at - 2,592,000`
  (30 × 86,400 seconds). A previous visit ending exactly 30 days earlier
  therefore makes the aircraft `new`. One ending a second later prevents it.
- `regular`: the number of that hex's visits with
  `started_at > L.started_at - 2,592,000` and `started_at <= L.started_at`,
  including `L`, is at least `REGULAR_VISIT_THRESHOLD` (10). Exactly 10 visits
  qualifies. The result is fixed for the duration of `L` and recalculated only
  when the next visit starts, like `new`.
- `visits_30d`: the number of that hex's visits with
  `started_at > now - 2,592,000`, where `now` is the time the response is
  built. It is a rolling count over the current 30 days, not a stored value.
  It falls as old visits leave the window, and is 0 for an aircraft that has
  not visited in the last 30 days.

The two values use different end points on purpose. `regular` describes the
latest visit, as the approved per-visit rule requires. `visits_30d` is the
dashboard's "Visits (30 days)" column and must stay current. While an aircraft
is in range, its latest visit started at most minutes ago, so the two counts
agree to within the visits that left the window since that visit started.
After the aircraft leaves, the column keeps falling while `regular` keeps its
value from the last visit. For example, an aircraft last seen 20 days ago
after 10 visits stays `regular`, but shows only the visits from the last 30
days. The README documents both windows.

### Migration and backfill

`init_db()` runs the migration once, in one `BEGIN IMMEDIATE` transaction,
when SQLite `PRAGMA user_version` is below 2, and sets it to 2 in the same
transaction. (Implementation note: the version marker replaces checking
whether the `visits` table existed, so an interrupted migration is retried
instead of leaving an empty `visits` table.) Steps:

1. Create the tables and add the new `aircraft_log` columns.
2. Build visits from `sightings` using the existing ordered `LAG(seen_at)`
   query: a gap greater than 900 seconds starts a new visit. Rebuild each
   visit's `emergency_details` from stored `squawk` and `emergency` values.
   Store `unusual_details` as `very_low_altitude` from stored altitude and
   ground state. Historical circling cannot be reconstructed, so leave it out.
3. If an `aircraft_log` row has no sightings, create one synthetic visit from
   `first_seen` to `last_seen` with `sample_count = times_seen`.
4. Set `visit_count` and `latest_visit_id` from the backfilled visits.
5. Copy remaining facts from `interesting_reason`:
   - `military` → `readsb_military = 1`
   - `helicopter` → `is_helicopter = 1`
   - `rare_type_<code>` → `rare_type_code`, using the first such token
   - `circling` → add `circling` to the latest visit's `unusual_details`

   Do not copy emergency, watchlist, low-altitude, first-sighting or many-times
   tokens; their replacements are derived from sightings, the watchlist and
   visits.
6. Keep the `interesting_reason` and `is_interesting` columns unchanged. The
   tracker no longer reads or writes them; a later release may drop them.

Later startups do not modify visits or categories.

### Pruning sightings

The tracker has no retention today. Visits are the durable record. After
migration, nothing recomputes visits from `sightings`, so deleting old
sightings does not change visits, `visit_count`, `new`, `regular` or
`visits_30d`. A future retention policy may prune `visits` only if it keeps,
for every hex, each visit that started in the last 30 days (for `visits_30d`)
and each visit that started or ended in the 30 days before its latest visit
started (for `new` and `regular`). Removing older visits
lowers lifetime `visit_count` only. If a hex's sightings are pruned before
migration, it gets the synthetic visit from step 3.

## API contract

The tracker exposes one ordered enum, `CategoryId`, in `openapi.json`, using
the rank order above. Python code and the API response use the same ordered
definition.

New schema objects:

```text
Category:
  id: CategoryId                 (required)
  label: string                  (required)
  details: string[]              (required, may be empty)

CategoryDefinition:
  id: CategoryId
  label: string
  rank: integer                  (1 = highest)
```

Field additions:

| Model / endpoint | Added fields |
|---|---|
| `AircraftSummary`, used by `/aircraft/interesting` and `/aircraft/{hex}/history.summary` | `categories: Category[]`, `primary_category: CategoryId or null`, `visits_30d: integer` |
| `CurrentSighting`, used by `/aircraft/current` | `categories: Category[]`, `primary_category: CategoryId or null`, `visits_30d: integer` |
| New `GET /categories` | `{ "categories": CategoryDefinition[] }` in rank order |

Compatibility for one release:

- `categories` is always present, even when empty. `primary_category` is
  returned as `null` when no category applies. Unlike other optional fields,
  these fields are not omitted when null or empty.
- `is_interesting` remains on `AircraftSummary` and equals
  `len(categories) > 0`. `times_seen` (samples) and `visit_count` (lifetime
  visits) are unchanged.
- `/aircraft/interesting?since_hours=N` returns aircraft with at least one
  category and `last_seen` in the window, newest first. `/aircraft/current`
  still returns every current aircraft, with or without categories.
- `interesting_reason` remains on summaries and current items for older
  dashboards. It is derived from `categories` in rank order and is not stored:

  | Category | Legacy tokens |
  |---|---|
  | `emergency` | `emergency_squawk_<code>` or `emergency_<value>` for each detail |
  | `watchlist` | `watchlist:<note>` for each note, or `watchlist` when no note exists; encode `%` and `,` in notes as `%25` and `%2C` |
  | `military`, `police`, `firefighting`, `medical`, `government`, `notable`, `helicopter` | Identifier |
  | `rare_type` | `rare_type_<code>` |
  | `unusual_behaviour` | Each detail (`circling` or `very_low_altitude`) |
  | `new` | `new`, renamed from `first_sighting` |
  | `regular` | `regular`, renamed from `many_times` |

  A release after the dashboard rollout removes `interesting_reason` and
  `is_interesting` from responses.

Response construction:

- `/aircraft/current` and `/aircraft/interesting` load the candidate rows'
  `aircraft_log`, latest visit, `plane_alert` row, watchlist matches and
  `visits_30d` in bounded queries. Use the `(hex, started_at)` index and avoid
  scanning `sightings` for categories.
- One tracker function, `derive_categories(facts)`, builds categories for every
  endpoint.
- `/aircraft/current` keeps distance ordering. The tracker does not choose
  dashboard focus; it provides `primary_category` and `/categories` ranks.

## Dashboard changes (`Ercenk/aircrafts`)

- **Domain model.** Add `categories: Category[]`, `primaryCategory:
  CategoryId | null` and `visits30d: number | null` to `Aircraft` and
  `InterestingAircraft`. `interesting` becomes `categories.length > 0`.
- **Category order.** Load `GET /categories` once per session. If it fails or
  returns 404 (old tracker), use a built-in fallback list in the tracker's rank
  order.
- **Pill.** Replace every "Interesting" badge with one pill showing the label
  for `primaryCategory`, in the colours above. This includes the live
  `AircraftList`, the interesting list and `AircraftDetail`. Aircraft without
  categories have no pill.
- **Reason column and detail row.** List all categories in rank order, joined
  with commas in the list and middle dots in the detail screen. Display each
  detail with underscores replaced by spaces, in parentheses after the label:
  `Emergency (squawk 7700)`, `Notable (Historic)`, `Unusual behaviour
  (circling)`. The exceptions are `Watchlist: <note>` and `Rare type <code>`.
  Multiple details are comma-separated in API order.
- **Column.** Rename "Times seen" to "Visits (30 days)" and show `visits30d`.
  On the old API, show `visit_count`, then `times_seen`, labelled "Visits". Make
  the same change in the detail screen.
- **Automatic selection.** Remove `getInterestingScore()`.
  `compareInterestingAircraft` compares the rank of `primaryCategory` (lower
  first), then distance (known first, nearer first), then hex. Only aircraft
  with at least one category are eligible. Dismissal and new-arrival behaviour
  in `useInterestingAutoNav` stays the same.
- **Old tracker compatibility.** When `categories` is missing, derive it from
  `interesting_reason`:

  | Legacy token | Category |
  |---|---|
  | `emergency_*` | `emergency`, with the suffix as detail |
  | `watchlist`, `watchlist:<note>` | `watchlist`, with the decoded note |
  | `military`, `police`, `firefighting`, `medical`, `government`, `notable`, `helicopter` | Same identifier |
  | `rare_type_<code>` | `rare_type`, with the code |
  | `circling`, `very_low_altitude` | `unusual_behaviour`, with the token |
  | `first_sighting`, `first_time`, `new` | `new` |
  | `many_times`, `regular` | `regular` |
  | Unknown | Ignored for categories |

  Sort the result by the fallback rank order and use its first category as
  primary. Keep the live squawk fallback: an emergency squawk on a current
  sighting adds `emergency` even if the tracker has not classified it yet. This
  preserves the existing behaviour of `isEmergencySquawk`.

## Rollout

1. Deploy the tracker first with `bash scripts/update-tracker.sh`. The migration
   runs at startup; the plane-alert download starts afterward in the
   background. Old dashboards still work, but show new tokens such as `new`,
   `regular` and `police` as plain text without a pill until step 2.
2. Deploy the dashboard with its update script.
3. In a later tracker release, remove `interesting_reason` and `is_interesting`
   from responses.

## Testing

Tracker (pytest, temporary SQLite, no network):

- Parse a checked-in fixture of real `plane-alert-db.csv` rows covering `Mil`,
  `Pol`, `Gov` and `Civ`; `Aerial Firefighter`, `Fire Fighting` and
  `Flying Doctors`; and a `Civ` Historic row. Include a five-character `$ICAO`,
  a duplicate hex and a missing required column.
- Test precedence and details in `derive_categories`, including multiple
  plane-alert categories, `notable` suppression, and readsb versus plane-alert
  military details.
- Make a previous visit end exactly 30 days before the latest visit starts and
  assert `new`; one second later, assert not `new`.
- Assert `regular` with exactly 10 visits in the window ending at the latest
  visit start and not with 9. Assert that a visit starting exactly 30 days
  before the latest visit start is outside the window.
- With a stubbed clock, assert that `visits_30d` counts visits started in the
  30 days before the response, drops a visit exactly 30 days after it started,
  and is 0 after 30 days of absence, while `regular` stays unchanged until a
  new visit starts.
- Test that a 900-second gap extends a visit and a 901-second gap starts one,
  and that visit-scoped emergency and unusual details reset on the new visit.
- Backfill from the current schema with visits, legacy tokens, no-sightings
  rows and emergency squawks. Assert that a second startup changes nothing.
- Keep the previous `plane_alert` copy after a failed or rejected download.
  While a stubbed download blocks, assert that a poll stores a sighting and
  `/health` responds, following the existing `tests/test_responsiveness.py`
  pattern.
- Assert API responses include `categories`, `primary_category`, `visits_30d`,
  `/categories` order and derived legacy `interesting_reason` tokens.
  `python export_openapi.py --check` passes.

Dashboard (Vitest):

- Render pills for every category with the expected label and colour. Aircraft
  without categories have no pill or "Interesting" badge.
- Format reason labels with details and handle legacy-token fallback, including
  `first_sighting`, `first_time`, `many_times`, `new`, `regular` and unknown
  tokens.
- Assert that the fallback rank order equals the `CategoryId` enum in a pinned
  copy of the tracker's `openapi.json`.
- Order automatic selection by primary rank, then distance and hex, with
  `/categories` both available and missing.
- Show the "Visits (30 days)" column with new and old API payloads.

## Out of scope

- Plane-alert images, operator and tag columns, and its per-tag CSV files
- Notifications or alerts
- Implementing sighting or visit retention
- Changing the rare-type, circling or low-altitude heuristics
- Changing the three-mile radius or polling cadence
