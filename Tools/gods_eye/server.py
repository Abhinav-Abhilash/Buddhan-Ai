"""
God's Eye 3D Spatial Intelligence Backend (Flask + Free Live Feeds).

Provides live airspace aircraft tracking (adsb.lol), nearest-aircraft
telemetry & Haversine distance/bearing math, ISS live orbit tracking
(wheretheiss.at + CelesTrak TLE), and Starlink constellation data (CelesTrak).
"""

from __future__ import annotations

import json
import math
import os
import socket
import sys
import threading
import time
import webbrowser
from typing import Any, Dict, List, Optional, Tuple

import requests
from flask import Flask, jsonify, render_template, request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from buddha_config import ADDRESS_AS, DEFAULT_LAT, DEFAULT_LON

GODS_EYE_PORT = int(os.getenv("BUDDHA_GODS_EYE_PORT", "5055"))
GODS_EYE_URL = f"http://127.0.0.1:{GODS_EYE_PORT}"
_STARLINK_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "DATA",
    "gods_eye_starlink.json",
)

_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
app = Flask(__name__, template_folder=_TEMPLATE_DIR)

_state_lock = threading.Lock()
_server_started = False
_browser_opened = False

_state: Dict[str, Any] = {
    "mode": "airspace",        # airspace | closest | iss | starlink
    "region": "india",
    "center_lat": 20.5937,
    "center_lon": 78.9629,
    "altitude_view": 1.6,
    "tactical": False,
    "focus_flight": None,
    "user_lat": DEFAULT_LAT,
    "user_lon": DEFAULT_LON,
    "status_text": "ORACLE GRID READY",
    "version": 1,
}

# Cache external feeds briefly to stay polite with free public APIs
_cache: Dict[str, Tuple[float, Any]] = {}

REGION_COORDS: Dict[str, Tuple[float, float, int, float]] = {
    "india": (20.5937, 78.9629, 250, 1.5),
    "kochi": (9.9312, 76.2673, 220, 0.85),
    "kerala": (10.3528, 76.5120, 220, 0.9),
    "delhi": (28.6139, 77.2090, 220, 0.9),
    "mumbai": (19.0760, 72.8777, 220, 0.9),
    "bangalore": (12.9716, 77.5946, 220, 0.9),
    "usa": (39.8283, -98.5795, 250, 1.7),
    "europe": (48.8566, 10.0, 250, 1.5),
    "dubai": (25.2048, 55.2708, 220, 0.9),
    "singapore": (1.3521, 103.8198, 220, 0.9),
    "world": (20.0, 40.0, 250, 2.3),
}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _compass_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> str:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    deg = (math.degrees(math.atan2(y, x)) + 360) % 360
    dirs = ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"]
    return dirs[int((deg + 22.5) // 45) % 8]


def _fetch_flights(lat: float, lon: float, radius_nm: int = 250) -> List[Dict[str, Any]]:
    cache_key = f"flights:{lat:.2f}:{lon:.2f}:{radius_nm}"
    now = time.time()
    if cache_key in _cache and now - _cache[cache_key][0] < 12:
        return _cache[cache_key][1]

    url = f"https://api.adsb.lol/v2/point/{lat}/{lon}/{min(250, radius_nm)}"
    try:
        resp = requests.get(url, timeout=10)
        if resp.status_code == 200:
            raw = resp.json().get("ac", [])
            flights: List[Dict[str, Any]] = []
            for ac in raw:
                alat = ac.get("lat")
                alon = ac.get("lon")
                if alat is None or alon is None:
                    continue
                callsign = (ac.get("flight") or ac.get("r") or ac.get("hex") or "UNKNOWN").strip()
                alt = ac.get("alt_baro")
                if alt == "ground":
                    alt = 0
                flights.append({
                    "hex": ac.get("hex", ""),
                    "callsign": callsign,
                    "type": ac.get("t") or ac.get("desc") or "",
                    "lat": float(alat),
                    "lon": float(alon),
                    "alt_ft": int(alt) if isinstance(alt, (int, float)) else 0,
                    "gs_kts": float(ac.get("gs") or 0),
                    "track": float(ac.get("track") or 0),
                    "dist_km": round(_haversine_km(DEFAULT_LAT, DEFAULT_LON, float(alat), float(alon)), 1),
                    "bearing": _compass_bearing(DEFAULT_LAT, DEFAULT_LON, float(alat), float(alon)),
                })
            _cache[cache_key] = (now, flights)
            return flights
    except Exception as exc:
        print(f"[GodsEye] adsb.lol fetch error: {exc}")
    return _cache.get(cache_key, (0, []))[1]


def _fetch_india_multi_flights() -> List[Dict[str, Any]]:
    """Combine major Indian airspace hubs (North, West, South, East) for rich national view."""
    cache_key = "flights:india_multi"
    now = time.time()
    if cache_key in _cache and now - _cache[cache_key][0] < 15:
        return _cache[cache_key][1]

    hubs = [
        (28.6139, 77.2090, 250),  # Delhi / North
        (19.0760, 72.8777, 250),  # Mumbai / West
        (12.9716, 77.5946, 250),  # South / Kochi+BLR
        (22.5726, 88.3639, 250),  # Kolkata / East
    ]
    merged: Dict[str, Dict[str, Any]] = {}
    for hlat, hlon, rad in hubs:
        for f in _fetch_flights(hlat, hlon, rad):
            merged[f["hex"] or f["callsign"]] = f
    flights = list(merged.values())
    _cache[cache_key] = (now, flights)
    return flights


def _fetch_iss_data() -> Dict[str, Any]:
    now = time.time()
    if "iss" in _cache and now - _cache["iss"][0] < 5:
        return _cache["iss"][1]

    info: Dict[str, Any] = {"name": "ISS (ZARYA)", "lat": 0.0, "lon": 0.0, "alt_km": 420.0, "velocity_kmh": 27600.0, "tle": []}
    try:
        r = requests.get("https://api.wheretheiss.at/v1/satellites/25544", timeout=8)
        if r.status_code == 200:
            d = r.json()
            info.update({
                "lat": float(d.get("latitude", 0)),
                "lon": float(d.get("longitude", 0)),
                "alt_km": round(float(d.get("altitude", 420)), 1),
                "velocity_kmh": round(float(d.get("velocity", 27600)), 0),
                "visibility": d.get("visibility", ""),
            })
    except Exception as exc:
        print(f"[GodsEye] wheretheiss error: {exc}")

    # Also grab TLE for client-side orbital arc
    if "iss_tle" in _cache and now - _cache["iss_tle"][0] < 1800:
        info["tle"] = _cache["iss_tle"][1]
    else:
        try:
            rt = requests.get("https://celestrak.org/NORAD/elements/gp.php?CATNR=25544&FORMAT=tle", timeout=8)
            if rt.status_code == 200:
                lines = [ln.strip() for ln in rt.text.splitlines() if ln.strip()]
                if len(lines) >= 3:
                    tle = lines[:3]
                    _cache["iss_tle"] = (now, tle)
                    info["tle"] = tle
        except Exception:
            pass

    _cache["iss"] = (now, info)
    return info


def _fetch_starlink_tles(limit: int = 350) -> List[Dict[str, str]]:
    now = time.time()
    if "starlink" in _cache and now - _cache["starlink"][0] < 7200:
        return _cache["starlink"][1][:limit]

    # Check 2-hour persistent disk cache first (CelesTrak rate-limits GP downloads to 1 per 2h)
    if os.path.isfile(_STARLINK_CACHE_FILE):
        try:
            with open(_STARLINK_CACHE_FILE, "r", encoding="utf-8") as f:
                cached = json.load(f)
            ts = float(cached.get("timestamp", 0))
            sats_disk = cached.get("satellites") or []
            if sats_disk and (now - ts < 7200):
                _cache["starlink"] = (ts, sats_disk)
                return sats_disk[:limit]
        except Exception:
            pass

    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) BUDDHA/1.0"}
    # Try fast JSON mirror first (no 2h 403 lock), then CelesTrak full constellation TLEs
    try:
        r = requests.get(
            "https://tle.ivanstanojevic.me/api/tle/?search=STARLINK&page-size=100",
            headers=hdr,
            timeout=6,
        )
        if r.status_code == 200:
            members = r.json().get("member") or []
            sats = [
                {"name": m.get("name", "STARLINK"), "tle1": m["line1"], "tle2": m["line2"]}
                for m in members
                if m.get("line1") and m.get("line2")
            ]
            if sats:
                _cache["starlink"] = (now, sats)
                try:
                    os.makedirs(os.path.dirname(_STARLINK_CACHE_FILE), exist_ok=True)
                    with open(_STARLINK_CACHE_FILE, "w", encoding="utf-8") as f:
                        json.dump({"timestamp": now, "satellites": sats}, f)
                except Exception:
                    pass
                return sats[:limit]
    except Exception as exc:
        print(f"[GodsEye] TLE mirror fetch error: {exc}")

    urls = [
        "https://celestrak.org/NORAD/elements/gp.php?NAME=STARLINK&FORMAT=tle",
        "https://celestrak.org/NORAD/elements/gp.php?GROUP=starlink&FORMAT=tle",
    ]
    for url in urls:
        try:
            r = requests.get(url, headers=hdr, timeout=8)
            if r.status_code != 200:
                continue
            lines = [ln.strip() for ln in r.text.splitlines() if ln.strip()]
            sats: List[Dict[str, str]] = []
            for i in range(0, len(lines) - 2, 3):
                if not (lines[i + 1].startswith("1 ") and lines[i + 2].startswith("2 ")):
                    continue
                sats.append({
                    "name": lines[i],
                    "tle1": lines[i + 1],
                    "tle2": lines[i + 2],
                })
                if len(sats) >= 800:
                    break
            if sats:
                _cache["starlink"] = (now, sats)
                try:
                    os.makedirs(os.path.dirname(_STARLINK_CACHE_FILE), exist_ok=True)
                    with open(_STARLINK_CACHE_FILE, "w", encoding="utf-8") as f:
                        json.dump({"timestamp": now, "satellites": sats}, f)
                except Exception:
                    pass
                return sats[:limit]
        except Exception as exc:
            print(f"[GodsEye] Starlink fetch error ({url}): {exc}")

    # Stale disk cache fallback if rate-limited/offline
    if os.path.isfile(_STARLINK_CACHE_FILE):
        try:
            with open(_STARLINK_CACHE_FILE, "r", encoding="utf-8") as f:
                sats_disk = (json.load(f).get("satellites") or [])[:limit]
            return sats_disk
        except Exception:
            pass
    return _cache.get("starlink", (0, []))[1][:limit]


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/state")
def api_state():
    with _state_lock:
        return jsonify(dict(_state))


@app.route("/api/flights")
def api_flights():
    region = (request.args.get("region") or _state.get("region") or "india").lower().strip()
    if region == "india":
        flights = _fetch_india_multi_flights()
    else:
        lat, lon, rad, _ = REGION_COORDS.get(region, (DEFAULT_LAT, DEFAULT_LON, 250, 1.0))
        flights = _fetch_flights(lat, lon, rad)
    return jsonify({"region": region, "count": len(flights), "flights": flights})


@app.route("/api/iss")
def api_iss():
    return jsonify(_fetch_iss_data())


@app.route("/api/starlink")
def api_starlink():
    limit = min(800, max(50, int(request.args.get("limit", "350"))))
    sats = _fetch_starlink_tles(limit=limit)
    return jsonify({"count": len(sats), "satellites": sats})


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_server_running(open_browser: bool = True) -> str:
    global _server_started, _browser_opened
    if not _server_started and not _port_in_use(GODS_EYE_PORT):
        def _run():
            import logging
            logging.getLogger("werkzeug").setLevel(logging.ERROR)
            app.run(host="127.0.0.1", port=GODS_EYE_PORT, debug=False, use_reloader=False)

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        _server_started = True
        for _ in range(25):
            if _port_in_use(GODS_EYE_PORT):
                break
            time.sleep(0.1)

    if open_browser and not _browser_opened:
        webbrowser.open(GODS_EYE_URL)
        _browser_opened = True
    return GODS_EYE_URL


def show_airspace(region: str = "india", tactical: bool = False) -> str:
    reg = (region or "india").lower().strip()
    lat, lon, _, alt_view = REGION_COORDS.get(reg, REGION_COORDS["india"])
    if reg == "india":
        flights = _fetch_india_multi_flights()
    else:
        flights = _fetch_flights(lat, lon, 250)

    with _state_lock:
        _state.update({
            "mode": "airspace",
            "region": reg,
            "center_lat": lat,
            "center_lon": lon,
            "altitude_view": alt_view,
            "tactical": bool(tactical),
            "focus_flight": None,
            "status_text": f"AIRSPACE: {reg.upper()} ({len(flights)} LIVE TRACKS)",
            "version": _state["version"] + 1,
        })
    ensure_server_running(open_browser=True)
    return f"Showing you live airspace above {reg.title()}, tracking {len(flights)} aircraft."


def find_closest_aircraft(lat: float = DEFAULT_LAT, lon: float = DEFAULT_LON) -> str:
    flights = _fetch_flights(lat, lon, 250)
    airborne = [
        {**f, "dist_km": round(_haversine_km(lat, lon, f["lat"], f["lon"]), 1),
         "bearing": _compass_bearing(lat, lon, f["lat"], f["lon"])}
        for f in flights
        if f.get("alt_ft", 0) > 100 or f.get("gs_kts", 0) > 40
    ]
    pool = airborne or flights
    if not pool:
        ensure_server_running(open_browser=True)
        return f"I opened God's Eye, {ADDRESS_AS}, but no live aircraft ADS-B tracks were returned nearby right now."

    pool.sort(key=lambda x: x["dist_km"])
    closest = pool[0]

    with _state_lock:
        _state.update({
            "mode": "closest",
            "region": "kochi",
            "center_lat": closest["lat"],
            "center_lon": closest["lon"],
            "altitude_view": 0.38,
            "tactical": True,
            "focus_flight": closest,
            "status_text": f"LOCK ON: {closest['callsign']} ({closest['dist_km']} KM {closest['bearing'].upper()})",
            "version": _state["version"] + 1,
        })
    ensure_server_running(open_browser=True)

    type_part = f" ({closest['type']})" if closest.get("type") else ""
    alt_part = f" at {closest['alt_ft']} feet" if closest.get("alt_ft") else ""
    return (
        f"The closest plane to you is {closest['callsign']}{type_part}, "
        f"about {closest['dist_km']} kilometers {closest['bearing']}{alt_part}."
    )


def track_iss() -> str:
    iss = _fetch_iss_data()
    with _state_lock:
        _state.update({
            "mode": "iss",
            "center_lat": iss["lat"],
            "center_lon": iss["lon"],
            "altitude_view": 1.75,
            "tactical": False,
            "focus_flight": iss,
            "status_text": f"ISS TELEMETRY: {iss['alt_km']} KM ALT | {int(iss['velocity_kmh'])} KM/H",
            "version": _state["version"] + 1,
        })
    ensure_server_running(open_browser=True)
    return (
        f"Tracking the International Space Station now, {ADDRESS_AS}. "
        f"It is at altitude {iss['alt_km']} kilometers, moving at {int(iss['velocity_kmh'])} kilometers per hour."
    )


def show_starlink() -> str:
    sats = _fetch_starlink_tles(limit=350)
    with _state_lock:
        _state.update({
            "mode": "starlink",
            "center_lat": DEFAULT_LAT,
            "center_lon": DEFAULT_LON,
            "altitude_view": 2.35,
            "tactical": False,
            "focus_flight": None,
            "status_text": f"STARLINK CONSTELLATION ({len(sats)} SATELLITES PLOTTED)",
            "version": _state["version"] + 1,
        })
    ensure_server_running(open_browser=True)
    return f"Displaying {len(sats)} live Starlink satellites in orbit around Earth, {ADDRESS_AS}."


def toggle_tactical(enabled: bool = True) -> str:
    with _state_lock:
        _state["tactical"] = bool(enabled)
        _state["status_text"] = "TACTICAL FLIR MODE ACTIVE" if enabled else "STANDARD SATELLITE VIEW"
        _state["version"] += 1
    ensure_server_running(open_browser=True)
    return "Tactical night-vision overlay enabled." if enabled else "Standard view restored."


def run_gods_eye_command(action: str = "airspace", region: str = "india", **_) -> str:
    act = (action or "airspace").lower().strip()
    if act in ("closest", "nearest", "closest_plane", "nearest_flight"):
        return find_closest_aircraft()
    if act in ("iss", "space_station"):
        return track_iss()
    if act in ("starlink", "satellites"):
        return show_starlink()
    if act in ("tactical", "night_vision", "radar"):
        return toggle_tactical(True)
    if act in ("normal", "satellite"):
        return toggle_tactical(False)
    return show_airspace(region=region)
