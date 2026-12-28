# Local Aircraft Tracker

## Solution description

This solution turns a local aircraft receiver's live feed into a searchable
record of nearby aircraft. It reads aircraft observations from readsb through
the local tar1090 web server, filters them to a configured radius, and stores
sightings in SQLite. A FastAPI service exposes current aircraft, historical
observations, aircraft summaries, cached identification and photos, flight
origin/destination information, and a user-managed watchlist.

tar1090 provides the separately installed map interface. This repository
implements the tracking and enrichment API; it does not contain a custom
frontend or the receiver/decoder installation.

This specification describes the current source code. Deployment health and
the cause of intermittent unresponsiveness have not been verified.

## Architecture

```text
Local readsb decoder
        |
        v
tar1090 web server: /tar1090/data/aircraft.json
        |
        v
FastAPI background polling worker
  - normalize observations
  - calculate distance and filter
  - classify and persist sightings
  - queue optional route and aircraft lookups
        |
        +---- SQLite: sightings, summaries, caches, watchlist
        |
        +---- Separate bounded worker for external enrichment
                - hexdb.io: aircraft identification
                - planespotters.net: aircraft photos
                - adsbdb.com: callsign origin/destination

API clients ----> FastAPI endpoints ----> SQLite / enrichment
Map users ------> separately installed tar1090
```

### Components

| Component | Responsibility |
| --- | --- |
| [main.py](main.py) | Configuration, background polling, normalization, classification, API models and endpoints |
| [db.py](db.py) | SQLite initialization, transactions, sightings, summaries, watchlist and caches |
| [categories.py](categories.py) | Category identifiers, precedence, details and legacy reason tokens |
| [plane_alert.py](plane_alert.py) | plane-alert-db download, validation and weekly refresh worker |
| [enrich.py](enrich.py) | External aircraft/photo/route lookups and cache policy |
| [export_openapi.py](export_openapi.py) | Export or check the generated API contract |
| [openapi.json](openapi.json) | Checked-in OpenAPI schema |
| [requests.http](requests.http) | Example API requests for the VS Code REST Client |

## Functional specification

### 1. Observation collection

- On application startup, initialize the database and launch a background
  polling task.
- One poller fetches `http://localhost/tar1090/data/aircraft.json` off the
  API event loop. The request has a 0.5-second connect timeout and a
  1.5-second read timeout, with one retry after a connection failure, timeout,
  HTTP 429, or HTTP 5xx.
- Persist sightings sequentially, then sleep for five seconds. The actual
  interval is fetch and processing time **plus** this sleep, not a guaranteed
  five-second sampling rate.
- Require a nonempty aircraft hex identifier and finite numeric latitude and
  longitude. Ignore invalid observations.
- Normalize hex identifiers to lowercase and trim flight callsigns.
- Accept both readsb ground formats: `ground: true` and
  `alt_baro: "ground"`.
- Preserve altitude, speed, heading, squawk and emergency information where
  available. Reject nonnumeric or nonfinite numeric values.
- Calculate great-circle distance from the configured home location and
  retain observations within three statute miles.
- Log one sighting per retained aircraft per processed poll, using the local
  logging time as a Unix timestamp. Sightings are samples, not distinct flights.

The home coordinates, radius, feed URL and polling delay are constants in
[main.py](main.py). The separately installed tar1090 map has its own location
configuration; changing one does not update the other.

### 2. Persistence and history

The SQLite file is `aircraft.db`, relative to the process working directory.
Connections commit on successful completion and close after use.

| Table | Stored information |
| --- | --- |
| `sightings` | Per-poll aircraft position, flight, altitude, ground status, speed, heading, squawk, emergency, distance and timestamp |
| `aircraft_log` | One summary per hex: first/last seen, sample and lifetime visit counts, last flight, latest visit, sticky airframe facts (readsb military, helicopter, rare type, readsb registration), and legacy `is_interesting`/`interesting_reason` columns that are no longer maintained |
| `visits` | One row per continuous stay in range: start, end, sample count, and the visit's emergency and unusual-behaviour details |
| `plane_alert`, `plane_alert_meta` | Last good copy of plane-alert-db (hex, `#CMPG` tag, Category), with source URL, ETag, fetch time and row count |
| `aircraft_meta` | Cached registration, manufacturer, type, owner, photo URLs, fetch time and lookup-failure marker |
| `flight_routes` | Callsign-keyed origin/destination JSON, fetch time and lookup-failure marker |
| `watchlist` | Hex and/or registration, optional note and creation time |

Indexes exist on sighting hex and timestamp, and on visit hex and start time.
There is no implemented retention, automatic pruning, archival or backup
workflow. Visits are the durable record of presence: once migrated, they are
never rebuilt from `sightings`, so pruning old sightings would not change
visits or categories.

### 3. Enrichment

- Newly observed aircraft trigger identification and photo lookups after their
  first sighting is stored. The info endpoint can also trigger these lookups.
- A separate worker handles optional lookups. The queue holds up to 128
  pending lookups, deduplicated by aircraft hex or normalized callsign.
  If the queue is full, the tracker logs the skipped lookups and still
  persists every retained sighting. A later poll can queue missing lookups.
- Successful aircraft metadata is cached for 30 days. Failed lookups use a
  one-hour cooldown per aircraft.
- External HTTP requests use a one-second connect and two-second read timeout.
  These are network idle timeouts, not hard total response deadlines; an
  in-flight request can delay graceful shutdown if a peer trickles data.
- Callsigns are uppercased and stripped of nonalphanumeric characters before
  route lookup.
- Route results and not-found results are cached for 24 hours; request failures
  are cached for one hour.
- Routes are joined to sightings and summaries when served. They are not
  immutable route snapshots for each historical sighting: refreshing a callsign
  cache can change the route shown against older observations.
- A slow provider can delay other optional lookups, but does not delay
  storing new sightings or handling API requests on the event loop.

### 4. Aircraft categories and watchlist

Each aircraft gets an ordered list of categories; the first is its
`primary_category`. An aircraft is interesting exactly when it has at least
one category. The tracker defines the order once ([categories.py](categories.py))
and publishes it as the `CategoryId` enum and `GET /categories`.

| Rank | Identifier | Applies when | Scope |
| --- | --- | --- | --- |
| 1 | `emergency` | Squawk 7500/7600/7700, or a readsb `emergency` other than `none`, in the latest visit | Latest visit |
| 2 | `watchlist` | A watchlist entry matches the hex, or the registration from readsb `r` or cached metadata | Airframe |
| 3 | `military` | readsb `dbFlags` bit 1 was ever set, or the plane-alert tag is `Mil` | Airframe |
| 4 | `police` | Plane-alert tag `Pol` | Airframe |
| 5 | `firefighting` | Plane-alert Category `Aerial Firefighter` or `Fire Fighting` | Airframe |
| 6 | `medical` | Plane-alert Category `Flying Doctors` | Airframe |
| 7 | `government` | Plane-alert tag `Gov` | Airframe |
| 8 | `notable` | In plane-alert, but none of ranks 3–7 came from plane-alert | Airframe |
| 9 | `rare_type` | After first-sighting enrichment, the type was logged for two or fewer aircraft | Airframe |
| 10 | `unusual_behaviour` | Circling or airborne below 500 ft in the latest visit | Latest visit |
| 11 | `helicopter` | Emitter category `A7` was ever reported | Airframe |
| 12 | `new` | No other visit ended in the 30 days before the latest visit started | Latest visit |
| 13 | `regular` | At least 10 visits started in the 30 days up to the latest visit's start | Latest visit |

Each category carries `details`: emergency triggers (`squawk_7700`,
`general`), watchlist notes (raw text, in watchlist order), the military
source (`readsb`, `plane-alert`), the plane-alert Category for ranks 4–8, the
rare ICAO type code, or `circling`/`very_low_altitude`.

A visit starts after a gap **greater than 15 minutes** since the aircraft's
previous sighting. `times_seen` counts samples and `visit_count` counts
lifetime visits. `visits_30d` counts visits that started in the 30 days before
the response, so it keeps falling after an aircraft leaves; `new` and
`regular` are fixed when a visit starts. An aircraft last seen 20 days ago
after 10 visits therefore stays `regular` while its 30-day count drops.
Emergency and unusual behaviour from an earlier visit do not carry over.

Military via readsb requires readsb to run with `--db-file` pointing to its
aircraft database (such as tar1090-db) so `dbFlags` and `r` are present.
Watchlist and plane-alert categories are evaluated when a response is built,
so removing a watchlist entry or a plane-alert row removes the category.
Watchlist entries match without a note.

**Plane-alert data.** A background worker downloads
[plane-alert-db](https://github.com/sdr-enthusiasts/plane-alert-db)
(`plane-alert-db.csv`) after startup, then weekly, using the stored ETag; after
a failure it retries hourly. Downloads are capped at 20 MB and 120 seconds,
and a file with missing columns or fewer than 1,000 valid rows is rejected.
The last good copy is kept in SQLite, and polling and the API never wait for
the download. Until the first download succeeds, plane-alert categories are
absent. The data is not committed to this repository; plane-alert-db is
available under the Open Database License 1.0, with contents under the
Database Contents License.

**Upgrade migration.** The first start of this version (SQLite
`user_version` below 2) backfills `visits` from stored sightings using the
same 15-minute gap, rebuilding emergency and low-altitude details. A summary
without sightings gets one visit from first to last seen. Military,
helicopter, the first rare type and circling are copied from the old
`interesting_reason` tokens. The migration runs once, in one transaction;
later starts do not rewrite visits or categories.

Heading history lives only in memory and resets on restart. Circling and
low-altitude flags are heuristics, not authoritative assessments.

## API contract

FastAPI provides interactive documentation at `/docs` and `/redoc`, plus the
live schema at `/openapi.json`. Optional null fields are omitted from the
aircraft response models.

| Method / path | Behavior |
| --- | --- |
| `GET /config` | Return configured latitude, longitude and radius |
| `GET /categories` | Category identifiers, labels and ranks in precedence order |
| `GET /aircraft/current` | Latest sighting per hex within the last ten seconds, nearest first, with categories; return `count` and `aircraft` |
| `GET /aircraft/timeline` | Newest-first sightings; optional `hex`, default `since_hours=24`, default `limit=500`, maximum 5,000; return `count` and `sightings` |
| `GET /aircraft/interesting` | Summaries with at least one category seen within the lookback window, default 168 hours, newest first; return `count` and `aircraft` |
| `GET /aircraft/{hex_code}/info` | Cached or freshly fetched aircraft information with latest available route; may return 404 for unavailable information |
| `GET /aircraft/{hex_code}/history` | Summary and oldest-first sightings, default `limit=1000`, maximum 10,000; return 404 when no sightings exist |
| `POST /watchlist` | Add an entry with hex and/or registration and optional note; return 400 if neither identifier is supplied |
| `GET /watchlist` | Return watchlist entries newest first |
| `DELETE /watchlist/{entry_id}` | Delete matching entry; currently returns success even if the ID does not exist |
| `GET /health` | Return `{"status":"ok"}` without checking dependencies or feed freshness |

Current aircraft and summaries (interesting, history) include `categories`
(each `{id, label, details}`), `primary_category` (always present; `null` when
there are no categories) and `visits_30d`. Summaries also include
`times_seen`, `visit_count` and `is_interesting` (true when any category
applies). `interesting_reason` is deprecated and kept for one release for older
dashboards: it is derived from the categories, with `first_sighting` renamed to
`new` and `many_times` to `regular`, and omitted when there are no categories.
Deploy the tracker before the dashboard. Response counts describe returned records, not total matches before limiting. Timeline
and history support a limit, not offset/cursor pagination. History limits select
the oldest records first. Query limits have upper bounds but no explicit
positive lower bounds in the current code.

No application-level authentication, authorization, rate limiting or CORS
configuration is implemented. Network exposure must be controlled separately.

## Error tracking and responsiveness

The tracker logs readsb and enrichment failures, queue saturation, polls
longer than one second, and API requests slower than one second. It does not
add tracker log entries for every successful request; Uvicorn's existing access
log is separate. Poll timing for every iteration is available by setting
`TRACKER_LOG_LEVEL=DEBUG` temporarily.

By default the tracker writes to `logs/tracker.log` in the checkout and to
the console (captured by journald under systemd). The file rotates at 2 MiB
with three backups. If the file cannot be opened, the tracker warns and
continues with console logging. To watch either log from the Pi:

```sh
tail -F logs/tracker.log
sudo journalctl -u aircraft-tracker.service -f
```

Set `TRACKER_LOG_PATH` to a path writable by the tracker account to change
the location. Under systemd, use `sudo systemctl edit aircraft-tracker.service`
with a drop-in such as the following, then restart the service:

```ini
[Service]
Environment=TRACKER_LOG_PATH=/absolute/path/to/tracker.log
```

`/health` still checks API responsiveness, not receiver feed freshness. If
polls fall behind, `/aircraft/current` can return an empty list after its
ten-second lookback. SQLite contention and the cost of scanning accumulated
sightings are separate risks. The change does not establish whether any
remaining kiosk or tar1090 connection drops originate in the tracker.

## Running and operating the service

Prerequisites:

- Python 3.10 or later, with dependencies installed from `requirements.txt`.
- A reachable local readsb/tar1090 feed.
- Write access to the working directory for SQLite.
- Write access to the tracker log path.
- Outbound access to enrichment services if identification/photos/routes are
  desired.

For a manual run on Linux, from the repository directory:

```sh
python3 -m venv venv
venv/bin/python -m pip install -r requirements.txt
venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

Use one application worker: each worker starts its own polling task, so multiple
workers would duplicate collection. Binding to `0.0.0.0` exposes the service on
available interfaces; restrict access using deployment/network controls.

### Raspberry Pi service and updates

On a Pi with systemd, install `python3-venv`, Git, and curl if needed. Run the
scripts as the non-root account that owns the checkout, not with `sudo`; the
scripts use `sudo` only for the systemd operations. Stop a manually started
tracker or other process using the same port before installing.

```sh
bash scripts/install-service.sh
bash scripts/update-tracker.sh
```

The installer creates or updates `aircraft-tracker.service`, uses the checkout
as its working directory (where `aircraft.db` lives), installs dependencies
in `venv`, and enables the service on boot. If you reinstall its configuration
while the service is running, run the updater to apply the new configuration.

To customize the install, set `TRACKER_VENV` (absolute or checkout-relative
path), `TRACKER_PORT` (default `8000`), and/or `TRACKER_SERVICE` (default
`aircraft-tracker.service`) before running the installer and keep the same values
for every update. Keep a custom virtualenv outside the checkout or add it to
the checkout's `.git/info/exclude`. If the tracker is already managed by a
compatible systemd service, skip the installer and set these values to match
the existing service. Set `TRACKER_HEALTH_URL` if the service is not reachable at
`http://127.0.0.1:<port>/health`.

The updater requires a clean checkout on a branch with a configured upstream.
It fetches and fast-forwards only, installs dependencies when the manifest has
changed since the last successful install, restarts the service, and checks
that systemd reports it active and `/health` responds at the configured URL.
It waits up to two minutes for `/health` (60 attempts, two seconds apart),
because the first start after an upgrade can run a database migration; set
`TRACKER_HEALTH_ATTEMPTS` to change this. The categories upgrade needs no
extra steps on the Pi: the migration runs on startup, and the plane-alert list
downloads in the background over outbound HTTPS to `raw.githubusercontent.com`.
A dependency install failure leaves the service
unrestarted; rerun the updater after fixing it. If the API still does not
respond after restart, inspect `sudo journalctl -u aircraft-tracker.service`
(or substitute your service name). `/health` checks API responsiveness, not
receiver-feed freshness.

### Development

Export and check the API schema:

```sh
python export_openapi.py
python export_openapi.py --check
```

Install the development dependencies with `python -m pip install -r
requirements-dev.txt`, then run `python -m pytest -q` for tracker regressions. On a
Linux development machine with Bash, Git, and `systemd-analyze`, run
`bash tests/test_install_service.sh` and `bash tests/test_update_tracker.sh` to
check the deployment helpers without installing or restarting a real service.

## Scope boundaries

Implemented scope is local observation collection, persistent history,
enrichment and an HTTP API. It does not include receiver provisioning, global
coverage, guaranteed real-time delivery, push notifications, flight-session
reconstruction, a custom map UI or an operational monitoring platform.
