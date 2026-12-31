# pulse_bogota

Backend-first REST API that estimates how busy a place is — without trying to
count people. It blends public signals into an **Activity Score (0–100)** and a
complementary **Discovery Score** so you can find quiet, interesting,
under-explored spots in Bogotá.

> "Find places worth visiting, not places everyone is visiting."

## Quickstart

Dependencies and tasks are managed with [uv](https://docs.astral.sh/uv/).

```bash
uv sync                       # create .venv and install all deps (incl. dev)
cp .env.example .env          # optional; all API keys are optional
uv run uvicorn app.main:app --reload
```


Open Swagger at <http://127.0.0.1:8000/docs>. On first start Alembic migrations
create the schema and ~14 real Bogotá places are seeded; the scheduler then
recalculates scores every 15 minutes and imports new places from OpenStreetMap
weekly (or on demand via `POST /importer/osm`).

## How scoring works

The **activity score** is a weighted blend: `traffic 40% · weather 25% · events
20% · popularity 15%`. Collectors call real APIs and **degrade gracefully**: if
an API key is missing or a request fails, that signal is dropped, the remaining
weights are renormalised, and `confidence` (share of weight available) drops.
Open-Meteo (weather, air) and TransMilenio (buses) work with no key; add `TOMTOM_API_KEY`,
`TICKETMASTER_API_KEY` and/or `GOOGLE_PLACES_API_KEY` to `.env` to enable the
rest. Events counts Ticketmaster events starting near each place within the
next `EVENTS_WINDOW_HOURS` (default 24h, radius `EVENTS_RADIUS_KM`, default
2 km).

The **discovery score** rewards calm, well-rated, little-known places, so a
quiet café can rank above a crowded landmark. Ambient noise is 20% of it when
known: `noise_db` is the approximate daytime level from the
[noise map](https://datosabiertos.bogota.gov.co/dataset/mapa-estrategico-de-ruido-diurno-jornada-ordinario-db-a)
of the Secretaría Distrital de Ambiente (2018-2021, CC BY 4.0).

## Key endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Liveness |
| GET/POST/PUT/DELETE | `/places`, `/places/{id}` | Place CRUD |
| GET | `/search?q=`, `/nearby?lat&lon&radius` | Find places |
| GET | `/activity/{place_id}` | `{score, status, confidence}` |
| GET | `/history/{place_id}` | Scoring history (append-only) |
| GET | `/forecast/{place_id}` | Hourly activity forecast (baseline or trained model) |
| GET | `/forecast/{place_id}/best-time` | Quietest & busiest predicted hour to visit |
| GET | `/anomalies[/{place_id}]` | Unusual readings (hour-aware z-score) |
| POST/GET | `/feedback/{place_id}` | Report / list real crowd levels (ground truth) |
| GET | `/top/busy` | Busiest places right now (quiet ranking: use `/discover/quiet`) |
| POST | `/engine/recalculate` | Score all places now |
| POST | `/collector/{weather,traffic,events,air,google}` | Run one collector |
| POST | `/importer/osm` | Discover & store new places from OpenStreetMap |
| GET | `/discover/{quiet,hidden,random,surprise}` | Discovery engine |
| GET | `/discover/pick?lat&lon&max_distance_km` | One place for this part of the day (location optional) |
| POST | `/recommendations/{id}/outcome` | Rate a pick: `going`, `liked`, `disliked` or `another` |
| GET | `/recommendations/stats` | Results per strategy: learned picks vs. chance |

Nearby buses (TransMilenio GTFS-Realtime, keyless) are recorded in the history
on every scheduled run and do not affect the score yet.

Air quality (Open-Meteo, keyless) is informative only: it never joins the
activity blend, but its raw values (PM2.5, European AQI) are stored per scoring
run as future model features. Visitor feedback ("quiet"/"moderate"/"busy")
becomes the training target for History rows within ±90 minutes, so the
forecast model learns from real labels when they exist.

`/discover/*` is the recommended endpoint for daily use — each recommendation
already carries `name`, `address`, `coordinates` ("lat,lon"), `maps_url` (opens
directly in Google Maps — handy for Apple Shortcuts' "Open URLs" action),
`activity_score`, `confidence` and `discovery_score`, so no follow-up call to
`/places/{id}` is needed just to find the place.

## Development

```bash
uv run pytest                                                       # tests (offline; network is mocked)
uv run ruff check . && uv run ruff format --check . && uv run pyright app tests  # same gate as CI
uv version --bump patch                                             # then commit + git tag vX.Y.Z
```

## Docker

The repo has no Compose file. To try the image locally with SQLite:

```bash
docker build -t pulse_bogota .
docker run --rm -p 8000:8000 pulse_bogota
```

The database lives inside that container and is lost when it stops. For
PostgreSQL, pass `DATABASE_URL`
(`postgresql+psycopg://user:password@host:5432/dbname`).

Outside Docker (bare `uvicorn --reload` and the test suite) the app defaults
to SQLite — no PostgreSQL needed for local development. The models and queries
are dialect-neutral, so both engines behave the same.

## Deployment

The app runs on a **Raspberry Pi (arm64)** that only pulls the prebuilt image,
never builds it. It has no authentication, so nginx serves it to LAN and VPN only.

- On every push to `main`, CI tests and then publishes a multi-arch image
  (amd64 + arm64) to `ghcr.io/dny1020/pulse_bogota`.
- Deployment is manual by design. The production `compose.yaml` lives in
  `/opt/pulse_bogota/` on the Pi and is versioned in the separate homelab repo;
  `.env` (`POSTGRES_PASSWORD`, API keys) lives only on the Pi.
- To release: bump the version, push, wait for CI, set the new tag in
  `compose.yaml` and run `docker compose pull && docker compose up -d` there.
- The Pi's nightly backup dumps the database. For a manual dump:
  `docker exec pulse-db pg_dump -U pulse pulse | gzip > backup.sql.gz`.

See `CLAUDE.md` for architecture and conventions.
