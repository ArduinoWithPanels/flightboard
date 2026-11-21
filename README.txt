# Overhead ADS-B Flight Board & 48H Track Replay

A locally hosted, Solari-style departure board and 48-hour historical track replay system powered by an **RTL-SDR v3**, **`dump1090`**, **`ultrafeeder`**, **FastAPI**, **SQLite**, and **Leaflet.js**. Built to monitor low-altitude overhead air traffic within a 6-mile radius of Denver International Airport (DEN).

## Features

- **Live Overhead Departure Board (`http://localhost:8085`)**
  - Filters live ADS-B traffic to a configurable **6-mile radius** around the receiver.
  - Displays flight callsign, airline/operator, origin/destination airports, aircraft type, altitude with climb/descent trends, groundspeed, and relative compass bearing/distance ("Where to Look").
  - Highlights new arrivals (30-second pulse), low-altitude traffic (`< 10,000 ft`), military airframes (callsign prefixes + US DoD `AE`/`AF` ICAO hex blocks), and emergency squawks (`7700`, `7600`, `7500`).
  - Automatic night-mode dimming (9:00 PM – 6:00 AM) with manual override.
- **Background Collector & Route Resolution**
  - Continuously logs passes and position breadcrumbs into a rolling **48-hour SQLite database** (`flights.db`) even when no browser is open.
  - Resolves origin/destination routes via ADSBdb with a 2-hour cache TTL and automatic round-trip leg correction for departing DEN climbs.
- **48-Hour Track Replay**
  - Interactive dark-mode Leaflet map with a 6-mile perimeter overlay and altitude-colored flight trails.
  - Timeline scrubber with `5x`, `15x`, and `60x` playback speeds, full-window replay, or single-flight pass isolation.
  - Filterable pass log (**Recent**, **Closest**, **Lowest**, **Mil**).

## Architecture

```text
RTL-SDR v3 ──> dump1090 (Port 30005 Beast TCP)
                 │
                 ▼
      adsb_ultrafeeder (tar1090 / readsb)
                 │ (aircraft.json)
                 ▼
      adsb_flightboard (FastAPI + SQLite) ──> Web UI (Port 8085)
```
## Quick Start
- Once cloned and your SDR is setup, download dump1090 zip from `https://github.com/MalcolmRobb/dump1090`
- Unzip file to a directory and cd into that directory
- `.\dump1090.exe --interactive --net --net-bo-port 30005 --gain 40`
- Change HOME_LAT and HOME_LON in a new .env file (Currently set to Aurora Reservior)
- docker compose up -d --build
- Open the dashboards:
  - Overhead Board & 48H Replay: http://localhost:8085
  - Raw tar1090 Map: http://localhost:8080

