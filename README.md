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
FastAPI background polling loop
  - normalize observations
  - calculate distance and filter
  - look up cached flight routes
  - classify and persist sightings
  - enrich newly observed aircraft
        |
        +---- SQLite: sightings, summaries, caches, watchlist
        |
        +---- External enrichment services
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
| [enrich.py](enrich.py) | External aircraft/photo/route lookups and cache policy |
| [export_openapi.py](export_openapi.py) | Export or check the generated API contract |
| [openapi.json](openapi.json) | Checked-in OpenAPI schema |
| [requests.http](requests.http) | Example API requests for the VS Code REST Client |

## Functional specification

### 1. Observation collection

- On application startup, initialize the database and launch a background
  polling task.
- Fetch `http://localhost/tar1090/data/aircraft.json` with a three-second
  request timeout.
- Process aircraft sequentially, then sleep for five seconds. The actual
  interval is processing time **plus** this sleep, not a guaranteed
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
| `aircraft_log` | One summary per hex: first/last seen, sample count, last flight and interesting status/reasons |
| `aircraft_meta` | Cached registration, manufacturer, type, owner, photo URLs, fetch time and lookup-failure marker |
| `flight_routes` | Callsign-keyed origin/destination JSON, fetch time and lookup-failure marker |
| `watchlist` | Hex and/or registration, optional note and creation time |

Indexes exist on sighting hex and timestamp. There is no implemented retention,
automatic pruning, archival or backup workflow.

### 3. Enrichment

- Newly observed aircraft trigger identification and photo lookups after their
  first sighting is stored. The info endpoint can also trigger these lookups.
- Aircraft metadata uses a 30-day cache, including failed lookups.
- Each identification and photo request has a four-second timeout.
- Flight route lookup is attempted for every retained observation, but cached
  results avoid repeated external requests.
- Callsigns are uppercased and stripped of nonalphanumeric characters before
  route lookup.
- Route results and not-found results are cached for 24 hours; request failures
  are cached for one hour.
- Routes are joined to sightings and summaries when served. They are not
  immutable route snapshots for each historical sighting: refreshing a callsign
  cache can change the route shown against older observations.
- Missing enrichment does not intentionally prevent the basic sighting record
  from being stored, although route lookup occurs before sighting persistence.

### 4. Interesting aircraft and watchlist

Classification logic exists for:

- Emergency squawks `7500`, `7600` and `7700`.
- A reported emergency other than `none`.
- Military aircraft identified by readsb's database flag.
- Rotorcraft identified by emitter category `A7`.
- First sightings.
- Airborne altitude below 500 feet.
- Possible circling, approximated by circular heading variation greater than
  40 degrees across six heading samples.
- Hex or registration watchlist matches.
- Rare types represented by at most two distinct logged aircraft.

**Current persistence differs from this intended classification.**
[db.py](db.py) accepts the polling classification reason but does not store it.
Instead, summaries are marked `first_time` on the first sample, unmarked on
samples 2 through 30, and marked `many_times` above 30 samples. Post-enrichment
reasons can be appended, but later sightings overwrite them. Startup also
recomputes all summary reasons using the sample-count rules.

Watchlist CRUD is implemented, but classification only treats a match as a hit
when its note is truthy. Therefore an entry with no note does not currently
produce a watchlist classification reason. Watchlist changes do not immediately
reclassify existing summaries.

Heading history lives only in memory and resets on restart. Circling and
low-altitude flags are heuristics, not authoritative assessments.

## API contract

FastAPI provides interactive documentation at `/docs` and `/redoc`, plus the
live schema at `/openapi.json`. Optional null fields are omitted from the
aircraft response models.

| Method / path | Behavior |
| --- | --- |
| `GET /config` | Return configured latitude, longitude and radius |
| `GET /aircraft/current` | Latest sighting per hex within the last ten seconds, nearest first; return `count` and `aircraft` |
| `GET /aircraft/timeline` | Newest-first sightings; optional `hex`, default `since_hours=24`, default `limit=500`, maximum 5,000; return `count` and `sightings` |
| `GET /aircraft/interesting` | Flagged summaries seen within the lookback window, default 168 hours, newest first; return `count` and `aircraft` |
| `GET /aircraft/{hex_code}/info` | Cached or freshly fetched aircraft information with latest available route; may return 404 for unavailable information |
| `GET /aircraft/{hex_code}/history` | Summary and oldest-first sightings, default `limit=1000`, maximum 10,000; return 404 when no sightings exist |
| `POST /watchlist` | Add an entry with hex and/or registration and optional note; return 400 if neither identifier is supplied |
| `GET /watchlist` | Return watchlist entries newest first |
| `DELETE /watchlist/{entry_id}` | Delete matching entry; currently returns success even if the ID does not exist |
| `GET /health` | Return `{"status":"ok"}` without checking dependencies or feed freshness |

Counts describe returned records, not total matches before limiting. Timeline
and history support a limit, not offset/cursor pagination. History limits select
the oldest records first. Query limits have upper bounds but no explicit
positive lower bounds in the current code.

No application-level authentication, authorization, rate limiting or CORS
configuration is implemented. Network exposure must be controlled separately.

## Error tracking and responsiveness

### What exists today

- Poll failures and some route/enrichment failures are printed to standard
  output with `[poll]`, `[route]` or `[enrich]` prefixes.
- Failure markers are stored in enrichment cache rows.
- Expected API errors use FastAPI HTTP errors.
- `/health` confirms only that its request handler can respond.

There is no implemented structured logging, error-event database, metrics,
request correlation, poll heartbeat, alerting or frontend error collection.
Whether stdout and server errors are retained depends on deployment logging,
which is not defined in this repository. Some identification failures are
converted to cache flags without logging; photo request failures are ignored.

### Plausible causes of unresponsiveness

These are source-level risks, not confirmed incident findings:

1. **Event-loop blocking:** the asynchronous polling loop directly executes
   synchronous HTTP requests and SQLite operations. While these run, the
   event loop cannot reliably schedule API work.
2. **Sequential enrichment:** route misses and new-aircraft identification/photo
   lookups accumulate delay as the number of aircraft increases. Configured
   request timeouts are not a hard end-to-end poll deadline.
3. **Freshness mismatch:** a poll delayed beyond ten seconds can make the
   current-aircraft endpoint appear empty despite receiver activity.
4. **Growing database workload:** sightings accumulate without retention;
   the current-aircraft query aggregates latest sightings across the full
   history. No workload benchmark has been performed.
5. **SQLite contention:** polling and request handlers use separate connections,
   with no explicit WAL configuration or contention monitoring.

API stalls and tar1090 map freezes must be investigated separately. This
repository does not establish whether they share a cause.

### Proposed reliability requirements (not yet implemented)

- Move blocking collection/enrichment work off the API event loop, or use
  asynchronous I/O with bounded concurrency.
- Track last poll attempt/success, duration, input and retained counts,
  consecutive failures and last error.
- Separate liveness from readiness; report degraded readiness when no
  successful poll has occurred for 30 seconds, even if cached history exists.
- Emit structured, timestamped errors with operation, exception details and
  stack traces for unexpected failures. Do not log credentials.
- Record request latency, HTTP failures, database lock failures and enrichment
  dependency latency/failures.
- Keep sighting persistence independent of optional enrichment availability.
- Establish explicit retention, backup and deployment-log policies.

Suggested acceptance checks for a future reliability change:

| Scenario | Proposed acceptance criterion |
| --- | --- |
| Slow external enrichment | With five concurrent clients over 60 seconds, `/health` and `/config` each have p95 latency below one second while dependencies are deliberately delayed |
| Feed outage | Readiness becomes degraded after 30 seconds without a successful poll; the failure is visible in retained logs; historical endpoints remain available |
| Recovery | Polling resumes without restart when the feed returns and readiness returns to healthy after a successful poll |
| Optional enrichment outage | In-range observations continue to be persisted without waiting for the failed enrichment service |
| Classification persistence | Emergency/watchlist reasons survive later sightings and restart; no-note watchlist entries match |
| Representative data volume | Measure current/timeline latency against an agreed aircraft load and retention period before setting production thresholds |

## Running and operating the service

Prerequisites:

- Python supporting the type syntax used in the source (3.10 or later), with
  `fastapi`, `uvicorn` and `requests` installed.
- A reachable local readsb/tar1090 feed.
- Write access to the working directory for SQLite.
- Outbound access to enrichment services if identification/photos/routes are
  desired.

Run from the repository directory using an environment containing these
dependencies:

```sh
uvicorn main:app --host 0.0.0.0 --port 8000
```

Use one application worker: each worker starts its own polling task, so multiple
workers would duplicate collection. Binding to `0.0.0.0` exposes the service on
available interfaces; restrict access using deployment/network controls.

Export and check the API schema:

```sh
python export_openapi.py
python export_openapi.py --check
```

This repository currently has no dependency manifest, automated test suite,
service definition or deployment configuration. The commands above describe
the application entry points, not a verified production deployment.

## Scope boundaries

Implemented scope is local observation collection, persistent history,
enrichment and an HTTP API. It does not include receiver provisioning, global
coverage, guaranteed real-time delivery, push notifications, flight-session
reconstruction, a custom map UI or an operational monitoring platform.
