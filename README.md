# Tesla Logbook

**A TeslaFi-style logbook for your self-hosted Tesla data.**

> This project is an unofficial community tool and is not affiliated with, endorsed by, or supported by the official TeslaMate project.

You switched from TeslaFi to a self-hosted data logger to keep your data
yours — but you miss TeslaFi's way of browsing it: pick a day, see every
drive and charge as a card, follow the battery curve. Grafana dashboards
are great for statistics, but they're not a logbook.

Tesla Logbook is that missing front-end. It rides on top of your existing
installation and reads its database (read-only) to present your drives,
charges and days the way TeslaFi does — fractional battery %, rated miles,
efficiency, costs — all self-hosted, all yours.

![Day view](docs/screenshot-day.png)

*Screenshots are from a real installation, with locations masked.*

## What you get

- **Day view** — a live status block (state, battery bar, rated range,
  temperatures, per-corner tire pressures), a battery chart for the day with
  **D/C badges** marking each drive and charge (click one to jump to its
  card), a timeline of drive/charge/parked cards, and day totals including
  parked ("phantom") drain.
- **Drive pages** — route map with a speed-colored trace and a scrub pin
  synced to the chart, elevation profile, per-point data table, weather at
  the drive's start, tire pressures, CSV export and a printable summary.
- **Charge pages** — charging curve, energy added vs used, efficiency,
  voltage/amperage, cost.
- **Calendar month & year views**, a **Year in Review**, road-trip grouping,
  parked-time analysis, speed & temperature efficiency breakdowns, battery
  health (estimated 100% range over time), tire log, software-update history,
  lifetime map, search and records pages.
- **TeslaFi touches** — fractional battery % computed from rated range (the
  way TeslaFi does it), dynamic battery icons, and optionally even TeslaFi's
  drive/charge numbering continued from an anchor pair you set (see
  `.env.example`).
- Light, dark and system themes.

![Drive view](docs/screenshot-drive.png)

## Requirements

- A working **TeslaMate** installation (Docker), with its PostgreSQL
  database. Developed and tested against **TeslaMate v4.5.0**.
- One car (the first car in TeslaMate is shown).
- Docker Compose on the same host/network as TeslaMate.

Nothing about your TeslaMate setup is changed: the Logbook connects with a
**read-only** database user, writes nothing back, and can be removed at any
time without affecting TeslaMate.

## Install

1. **Create the read-only database user** (once):

   ```sh
   # edit the password in setup-db-user.sql first
   docker exec -i <your-teslamate-db-container> psql -U teslamate -d teslamate < setup-db-user.sql
   ```

2. **Configure:**

   ```sh
   cp .env.example .env
   # set at least TZ, ELECTRICITY_RATE and UI_DB_PASSWORD (same password as step 1)
   ```

   `DB_HOST` must be reachable from the Logbook container on TeslaMate's
   Docker network — with the stock TeslaMate compose file it is `database`.

3. **Start it:**

   ```sh
   docker compose up -d --build
   ```

   The compose file joins TeslaMate's Docker network
   (`teslamate_default`). If your TeslaMate compose project has a different
   name, adjust the network name at the bottom of `docker-compose.yml`.

4. Open **http://your-host:4001**.

## Configuration

All configuration is through `.env` — see `.env.example` for the full list.
The important ones:

| Variable | Meaning |
|---|---|
| `TZ` | Timezone for all displayed times |
| `ELECTRICITY_RATE` | Home electricity price ($/kWh) for cost figures |
| `RATED_WH_MI` | Your car's rated Wh per rated mile (drive energy math) |
| `LOGGER_URL` | URL of your logger's web UI (geofence-editor link) |
| `DB_HOST` / `DB_NAME` / `DB_USER` / `UI_DB_PASSWORD` | Database connection |
| `TF_*_ANCHOR_*` | Optional: continue TeslaFi's drive/charge numbering |

Weather shown on drive cards comes from the free Open-Meteo archive API and
is cached locally in the `data/` volume, together with the tire log and the
list of drives you hide from the UI.

## Please note

- **No authentication.** The Logbook is designed for a trusted home LAN,
  like TeslaMate itself. Don't expose it to the internet as-is.
- **The TeslaMate database schema is not a stable public interface** — the
  TeslaMate project says so itself. The Logbook reads it directly, so a
  future TeslaMate release could in principle break a page until the
  Logbook is updated. In practice the core tables change rarely.
- Some things TeslaFi shows can't be reproduced because TeslaMate doesn't
  record them (battery temperature, FSD usage, Supercharger invoices,
  charge-limit %). Where the data doesn't exist, the Logbook shows nothing
  rather than a made-up number.

## Extras

`extras/ha-mqtt-discovery/` contains Home Assistant MQTT discovery payloads
that publish TeslaMate's MQTT topics as a tidy set of Home Assistant
entities (state, battery, location, doors, sentry, charge port, …) with
metric→imperial conversions — the same setup the author's own Home
Assistant uses.

## License

MIT — see [LICENSE](LICENSE).

Not affiliated with Tesla, Inc. or TeslaFi.
