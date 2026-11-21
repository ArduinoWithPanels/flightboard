import asyncio
import math
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from typing import Optional

import httpx
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

HOME_LAT = float(os.getenv("HOME_LAT", "39.58367124428923"))
HOME_LON = float(os.getenv("HOME_LON", "-104.68893359234701"))
MAX_RADIUS_MILES = float(os.getenv("MAX_RADIUS_MILES", "6"))
RETENTION_SECONDS = int(os.getenv("RETENTION_HOURS", "48")) * 3600
ULTRAFEEDER_URL = os.getenv("ULTRAFEEDER_URL", "http://ultrafeeder:80/data/aircraft.json")
DB_PATH = "/data/flights.db"
PASS_GAP_SECONDS = 1800  # 15 minutes separates distinct passes of the same airframe
ROUTE_CACHE_TTL = 7200  # 2 hours to handle round-trip callsign reuse

MILITARY_PREFIXES = (
    "RCH", "REACH", "SPAR", "PAT", "CNV", "NAVY", "AF1", "AF2",
    "SAM", "EXEC", "BOXER", "KING", "JOLLY", "PEDRO", "EVAC",
    "COBRA", "VIPER", "DOOM", "TIGER", "JEDI", "SWIFT", "ANGRY",
    "DRAGO", "HAWK", "EAGLE", "BUCK", "RAM", "LOBO", "BONE", "VALOR",
    "ARMY", "GUARD", "USAF", "MC", "CG"
)

AIRLINES = {
    "UAL": "United Airlines", "SWA": "Southwest Airlines", "FFT": "Frontier Airlines",
    "SKW": "SkyWest Airlines", "AAL": "American Airlines", "DAL": "Delta Air Lines",
    "ASA": "Alaska Airlines", "JBU": "JetBlue Airways", "NKS": "Spirit Airlines",
    "FDX": "FedEx Express", "UPS": "UPS Airlines", "RPA": "Republic Airways",
    "ENY": "Envoy Air", "EDV": "Endeavor Air", "QXE": "Horizon Air",
    "BAW": "British Airways", "DLH": "Lufthansa", "ACA": "Air Canada", "EJA": "NetJets"
}

latest_live_snapshot = {"total_tracked": 0, "overhead": [], "timestamp": 0}
route_in_flight = set()


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db():
    os.makedirs("/data", exist_ok=True)
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS routes (
            callsign TEXT PRIMARY KEY,
            airline TEXT,
            origin_code TEXT,
            origin_city TEXT,
            dest_code TEXT,
            dest_city TEXT,
            status TEXT,
            updated_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS passes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hex TEXT NOT NULL,
            callsign TEXT,
            airline TEXT,
            origin_code TEXT,
            origin_city TEXT,
            dest_code TEXT,
            dest_city TEXT,
            aircraft_type TEXT,
            is_military INTEGER DEFAULT 0,
            first_seen INTEGER NOT NULL,
            last_seen INTEGER NOT NULL,
            min_distance_mi REAL,
            min_altitude_ft INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_passes_seen ON passes(last_seen DESC);
        CREATE INDEX IF NOT EXISTS idx_passes_hex ON passes(hex, last_seen DESC);

        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pass_id INTEGER NOT NULL,
            hex TEXT NOT NULL,
            callsign TEXT,
            timestamp INTEGER NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            altitude_ft INTEGER,
            baro_rate INTEGER,
            speed_kt REAL,
            track_deg REAL,
            distance_mi REAL,
            bearing_deg REAL,
            squawk TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_positions_ts ON positions(timestamp);
        CREATE INDEX IF NOT EXISTS idx_positions_pass ON positions(pass_id, timestamp);
    """)
    conn.commit()
    conn.close()


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2
    )
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def bearing_from_home(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    d_lon = math.radians(lon2 - lon1)
    y = math.sin(d_lon) * math.cos(math.radians(lat2))
    x = math.cos(math.radians(lat1)) * math.sin(math.radians(lat2)) - math.sin(
        math.radians(lat1)
    ) * math.cos(math.radians(lat2)) * math.cos(d_lon)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def is_military(plane: dict, callsign: str) -> bool:
    db_flags = plane.get("dbFlags") or 0
    if db_flags & 1:
        return True
    if callsign and callsign.upper().startswith(MILITARY_PREFIXES):
        return True
    return False


def fallback_airline(callsign: str, mil: bool) -> str:
    if mil:
        return "Military / Government"
    if not callsign:
        return "Private / Unlisted"
    prefix = callsign[:3].upper()
    if prefix in AIRLINES:
        return AIRLINES[prefix]
    if callsign.upper().startswith("N"):
        return "Private (US Reg)"
    return "Commercial / Charter"


async def lookup_route_bg(callsign: str, client: httpx.AsyncClient, is_departing_den: bool = False):
    if not callsign or len(callsign) < 4 or callsign in route_in_flight:
        return
    route_in_flight.add(callsign)
    try:
        resp = await client.get(
            f"https://api.adsbdb.com/v0/callsign/{callsign}", timeout=6.0
        )
        now = int(time.time())
        conn = get_db()
        if resp.status_code == 200:
            data = resp.json()
            route = (data.get("response") or {}).get("flightroute") or {}
            origin = route.get("origin") or {}
            dest = route.get("destination") or {}
            airline_obj = route.get("airline") or {}

            if origin and dest:
                airline_name = airline_obj.get("name")
                o_code = origin.get("iata_code") or origin.get("icao_code") or "--"
                o_city = origin.get("municipality") or origin.get("name") or ""
                d_code = dest.get("iata_code") or dest.get("icao_code") or "--"
                d_city = dest.get("municipality") or dest.get("name") or ""

                # If physically climbing out near DEN but API returned the inbound leg, swap them
                if is_departing_den and d_code == "DEN" and o_code != "DEN":
                    o_code, d_code = d_code, o_code
                    o_city, d_city = d_city, o_city

                conn.execute(
                    """INSERT OR REPLACE INTO routes
                       (callsign, airline, origin_code, origin_city, dest_code, dest_city, status, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'found', ?)""",
                    (callsign, airline_name, o_code, o_city, d_code, d_city, now),
                )
                conn.execute(
                    """UPDATE passes
                       SET airline = COALESCE(?, airline),
                           origin_code = ?, origin_city = ?,
                           dest_code = ?, dest_city = ?
                       WHERE callsign = ? AND last_seen > ?""",
                    (airline_name, o_code, o_city, d_code, d_city, callsign, now - 3600),
                )
                conn.commit()
                conn.close()
                return

        conn.execute(
            """INSERT OR REPLACE INTO routes
               (callsign, airline, origin_code, origin_city, dest_code, dest_city, status, updated_at)
               VALUES (?, NULL, '--', '', '--', '', 'not_found', ?)""",
            (callsign, now),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass
    finally:
        route_in_flight.discard(callsign)


async def collector_loop():
    last_cleanup = 0
    async with httpx.AsyncClient() as client:
        while True:
            try:
                resp = await client.get(ULTRAFEEDER_URL, timeout=2.5)
                if resp.status_code == 200:
                    payload = resp.json()
                    all_aircraft = payload.get("aircraft") or []
                    now = int(time.time())

                    conn = get_db()
                    overhead_list = []

                    for p in all_aircraft:
                        lat = p.get("lat")
                        lon = p.get("lon")
                        hex_id = (p.get("hex") or "").strip().lower()
                        seen_pos = p.get("seen_pos") or 0

                        # Skip missing coords, TIS-B radar ghosts (~), or stale repeated packets
                        if lat is None or lon is None or not hex_id or hex_id.startswith("~") or seen_pos > 5:
                            continue

                        dist = haversine_miles(HOME_LAT, HOME_LON, lat, lon)
                        if dist > MAX_RADIUS_MILES:
                            continue

                        brng = bearing_from_home(HOME_LAT, HOME_LON, lat, lon)
                        clean_flight = (p.get("flight") or "").strip()
                        display_id = clean_flight or hex_id.upper()
                        mil = is_military(p, clean_flight)
                        ac_type = p.get("t") or ""
                        raw_alt = p.get("alt_baro")
                        num_alt = raw_alt if isinstance(raw_alt, (int, float)) else None
                        baro_rate = p.get("baro_rate")
                        gs = p.get("gs")
                        track = p.get("track")
                        squawk = str(p.get("squawk")) if p.get("squawk") is not None else None

                        # Check cached route (2-hour freshness window)
                        route_row = None
                        if clean_flight:
                            route_row = conn.execute(
                                "SELECT * FROM routes WHERE callsign = ? AND updated_at > ?",
                                (clean_flight, now - ROUTE_CACHE_TTL),
                            ).fetchone()
                            if not route_row:
                                departing_den = (
                                    num_alt is not None
                                    and num_alt < 16000
                                    and baro_rate is not None
                                    and baro_rate > 600
                                )
                                asyncio.create_task(lookup_route_bg(clean_flight, client, departing_den))

                        airline_name = (
                            (route_row["airline"] if route_row and route_row["airline"] else None)
                            or fallback_airline(clean_flight, mil)
                        )
                        o_code = route_row["origin_code"] if route_row else None
                        o_city = route_row["origin_city"] if route_row else ""
                        d_code = route_row["dest_code"] if route_row else None
                        d_city = route_row["dest_city"] if route_row else ""
                        r_status = route_row["status"] if route_row else ("loading" if len(clean_flight) >= 4 else "not_found")

                        # Find or create active pass
                        active_pass = conn.execute(
                            """SELECT * FROM passes
                               WHERE hex = ? AND last_seen >= ?
                               ORDER BY last_seen DESC LIMIT 1""",
                            (hex_id, now - PASS_GAP_SECONDS),
                        ).fetchone()

                        if active_pass:
                            pass_id = active_pass["id"]
                            new_min_dist = min(active_pass["min_distance_mi"] or dist, dist)
                            prev_alt = active_pass["min_altitude_ft"]
                            new_min_alt = (
                                min(prev_alt, int(num_alt))
                                if (prev_alt is not None and num_alt is not None)
                                else (int(num_alt) if num_alt is not None else prev_alt)
                            )
                            conn.execute(
                                """UPDATE passes
                                   SET callsign = COALESCE(NULLIF(?, ''), callsign),
                                       airline = ?,
                                       origin_code = COALESCE(?, origin_code),
                                       origin_city = COALESCE(NULLIF(?, ''), origin_city),
                                       dest_code = COALESCE(?, dest_code),
                                       dest_city = COALESCE(NULLIF(?, ''), dest_city),
                                       aircraft_type = COALESCE(NULLIF(?, ''), aircraft_type),
                                       is_military = MAX(is_military, ?),
                                       last_seen = ?,
                                       min_distance_mi = ?,
                                       min_altitude_ft = ?
                                   WHERE id = ?""",
                                (
                                    clean_flight, airline_name, o_code, o_city, d_code, d_city,
                                    ac_type, 1 if mil else 0, now, new_min_dist, new_min_alt, pass_id,
                                ),
                            )
                        else:
                            cur = conn.execute(
                                """INSERT INTO passes
                                   (hex, callsign, airline, origin_code, origin_city, dest_code, dest_city,
                                    aircraft_type, is_military, first_seen, last_seen, min_distance_mi, min_altitude_ft)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    hex_id, clean_flight, airline_name, o_code, o_city, d_code, d_city,
                                    ac_type, 1 if mil else 0, now, now, dist,
                                    int(num_alt) if num_alt is not None else None,
                                ),
                            )
                            pass_id = cur.lastrowid

                        conn.execute(
                            """INSERT INTO positions
                               (pass_id, hex, callsign, timestamp, lat, lon, altitude_ft,
                                baro_rate, speed_kt, track_deg, distance_mi, bearing_deg, squawk)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                pass_id, hex_id, display_id, now, lat, lon,
                                int(num_alt) if num_alt is not None else None,
                                int(baro_rate) if baro_rate is not None else None,
                                gs, track, dist, brng, squawk,
                            ),
                        )

                        overhead_list.append({
                            "hex": hex_id,
                            "displayId": display_id,
                            "cleanFlight": clean_flight,
                            "airline": airline_name,
                            "originCode": o_code,
                            "originCity": o_city,
                            "destCode": d_code,
                            "destCity": d_city,
                            "routeStatus": r_status,
                            "t": ac_type,
                            "alt_baro": raw_alt,
                            "baro_rate": baro_rate,
                            "gs": gs,
                            "track": track,
                            "squawk": squawk,
                            "isMilitary": mil,
                            "dist": dist,
                            "bearingDeg": brng,
                            "lat": lat,
                            "lon": lon,
                        })

                    # Prune records older than 48 hours every 10 minutes
                    if now - last_cleanup > 600:
                        cutoff = now - RETENTION_SECONDS
                        conn.execute("DELETE FROM positions WHERE timestamp < ?", (cutoff,))
                        conn.execute("DELETE FROM passes WHERE last_seen < ?", (cutoff,))
                        conn.execute("DELETE FROM routes WHERE updated_at < ?", (now - ROUTE_CACHE_TTL,))
                        last_cleanup = now

                    conn.commit()
                    conn.close()

                    overhead_list.sort(key=lambda x: x["dist"])
                    latest_live_snapshot["total_tracked"] = len(all_aircraft)
                    latest_live_snapshot["overhead"] = overhead_list
                    latest_live_snapshot["timestamp"] = now

            except Exception:
                pass

            await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(collector_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
async def serve_index():
    return FileResponse("static/index.html")


@app.get("/api/config")
async def get_config():
    return {
        "homeLat": HOME_LAT,
        "homeLon": HOME_LON,
        "maxRadiusMiles": MAX_RADIUS_MILES,
        "retentionHours": RETENTION_SECONDS // 3600,
    }


@app.get("/api/live")
async def get_live():
    return latest_live_snapshot


@app.get("/api/passes")
async def get_passes(
    sort: str = Query("recent", pattern="^(recent|closest|lowest|military)$"),
    limit: int = Query(100, ge=1, le=500),
):
    conn = get_db()
    cutoff = int(time.time()) - RETENTION_SECONDS
    where = """
        WHERE p.last_seen >= ?
          AND (SELECT COUNT(*) FROM positions pos WHERE pos.pass_id = p.id) >= 3
    """
    order = "ORDER BY p.last_seen DESC"

    if sort == "closest":
        order = "ORDER BY p.min_distance_mi ASC"
    elif sort == "lowest":
        where += " AND p.min_altitude_ft IS NOT NULL"
        order = "ORDER BY p.min_altitude_ft ASC"
    elif sort == "military":
        where += " AND p.is_military = 1"
        order = "ORDER BY p.last_seen DESC"

    total_row = conn.execute(
    f"SELECT COUNT(*) AS cnt, COUNT(DISTINCT p.hex) AS uniq FROM passes p {where}", (cutoff,)
).fetchone()
    total_count = total_row["cnt"] if total_row else 0
    unique_count = total_row["uniq"] if total_row else 0

    rows = conn.execute(
        f"SELECT p.* FROM passes p {where} {order} LIMIT ?", (cutoff, limit)
    ).fetchall()
    conn.close()
    return {"total": total_count, "unique": unique_count, "passes": [dict(r) for r in rows]}


@app.get("/api/replay")
async def get_replay(
    start: Optional[int] = None,
    end: Optional[int] = None,
    pass_id: Optional[int] = None,
):
    conn = get_db()
    now = int(time.time())

    if pass_id is not None:
        p_row = conn.execute("SELECT * FROM passes WHERE id = ?", (pass_id,)).fetchone()
        if not p_row:
            conn.close()
            return {"start": now, "end": now, "tracks": []}

        start = p_row["first_seen"]
        end = p_row["last_seen"]

        pos_rows = conn.execute(
            """SELECT pos.*, p.airline, p.origin_code, p.dest_code, p.aircraft_type, p.is_military
               FROM positions pos
               LEFT JOIN passes p ON pos.pass_id = p.id
               WHERE pos.pass_id = ?
               ORDER BY pos.timestamp ASC""",
            (pass_id,),
        ).fetchall()
    else:
        end = end or now
        start = start or (end - 3600)

        pos_rows = conn.execute(
            """SELECT pos.*, p.airline, p.origin_code, p.dest_code, p.aircraft_type, p.is_military
               FROM positions pos
               LEFT JOIN passes p ON pos.pass_id = p.id
               WHERE pos.timestamp BETWEEN ? AND ?
               ORDER BY pos.pass_id, pos.timestamp ASC""",
            (start, end),
        ).fetchall()

    conn.close()

    tracks_map = {}
    for r in pos_rows:
        pid = r["pass_id"]
        if pid not in tracks_map:
            tracks_map[pid] = {
                "pass_id": pid,
                "hex": r["hex"],
                "callsign": r["callsign"],
                "airline": r["airline"],
                "origin_code": r["origin_code"],
                "dest_code": r["dest_code"],
                "aircraft_type": r["aircraft_type"],
                "is_military": bool(r["is_military"]),
                "points": [],
            }
        tracks_map[pid]["points"].append({
            "t": r["timestamp"],
            "lat": r["lat"],
            "lon": r["lon"],
            "alt": r["altitude_ft"],
            "gs": r["speed_kt"],
            "hdg": r["track_deg"],
            "dist": r["distance_mi"],
            "brng": r["bearing_deg"],
        })

    return {"start": start, "end": end, "tracks": list(tracks_map.values())}