"""
Build route/data/us_highway_points.csv (ref,lat,lon) for the highway-snap tier:
OSM line geometry of US/state routes, reduced to the single nearest point to
each station-city (so the vendored file stays ~50 KB). One-time, offline.

Run:  python scripts/build_highway_points.py [--states GA,FL]
"""

import argparse
import csv
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(__file__)
OPIS = os.path.join(HERE, "..", "fuel-prices-for-be-assessment.csv")
OUT = os.path.join(HERE, "..", "route", "data", "us_highway_points.csv")
CACHE_DIR = os.path.join(HERE, "..", ".highway_cache")
SAMPLE_MI = 2.0

MIRRORS = [
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
STATES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS "
    "MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV "
    "WI WY DC".split()
)

# Reuse the app's parser/canon so harvest and loader agree exactly.
sys.path.insert(0, os.path.join(HERE, ".."))
from route.services.address_parser import parse_address  # noqa: E402
from route.services.geocoding import (  # noqa: E402
    ExitIndex,
    canon_highway,
    load_city_coords,
)

CITIES = os.path.join(HERE, "..", "route", "data", "us_cities.csv")
EXITS = os.path.join(HERE, "..", "route", "data", "us_highway_exits.csv")
# Keep a highway point only if it's within this many miles of a station-city
# that references that route -- everything else is irrelevant to snapping and
# would just bloat the vendored file.
ANCHOR_MI = 30.0


def haversine(a, b, c, d):
    R = 3958.8
    p1, p2 = math.radians(a), math.radians(c)
    dphi, dlam = math.radians(c - a), math.radians(d - b)
    x = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.asin(math.sqrt(x))


def anchors_by_state():
    """
    state -> {canon_ref -> [(lat, lon), ...]} of station-city centroids, for
    only the stations the loader can't already place via an exact exit or a
    nearby interstate exit.  Harvesting line geometry for the rest would be
    wasted -- they're already located.
    """
    US = set(STATES)
    cities = load_city_coords(CITIES)
    exit_idx = ExitIndex.load(EXITS)
    anchors: dict[str, dict[str, list[tuple[float, float]]]] = {}
    seen = set()
    with open(OPIS, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            oid = r["OPIS Truckstop ID"].strip()
            st = r["State"].strip().upper()
            city = r["City"].strip().lower()
            if not oid or st not in US or oid in seen:
                continue
            seen.add(oid)
            centroid = cities.get((city, st))
            if centroid is None:
                continue
            parsed = parse_address(r["Address"])
            # Tier 1: exact exit already resolves it.
            if parsed.exit and any(
                exit_idx.lookup(h, parsed.exit) for h in parsed.highways
            ):
                continue
            # Tier 2a: a nearby interstate exit already resolves it.
            if exit_idx.nearest(parsed.highways, centroid[0], centroid[1]) is not None:
                continue
            # Residual -- needs line geometry.
            for hw in parsed.highways:
                ref = canon_highway(hw, st)
                anchors.setdefault(st, {}).setdefault(ref, []).append(centroid)
    return anchors


def overpass(query):
    data = urllib.parse.urlencode({"data": query}).encode()
    for ep in MIRRORS:
        try:
            req = urllib.request.Request(ep, data=data, headers={
                "User-Agent": "route-fuel-optimization/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=280) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            print(f"    {ep.split('/')[2]} failed: {type(e).__name__}", file=sys.stderr)
            time.sleep(3)
    return None


def sample_way(coords):
    """Keep the first point, then one roughly every SAMPLE_MI miles."""
    if not coords:
        return []
    kept = [coords[0]]
    acc = 0.0
    prev = coords[0]
    for lat, lon in coords[1:]:
        acc += haversine(prev[0], prev[1], lat, lon)
        prev = (lat, lon)
        if acc >= SAMPLE_MI:
            kept.append((lat, lon))
            acc = 0.0
    return kept


def fetch_state(state, anchors):
    query = f"""
    [out:json][timeout:280];
    area["ISO3166-2"="US-{state}"][admin_level=4]->.a;
    way(area.a)[highway~"^(motorway|trunk|primary)$"][ref];
    out geom;
    """
    j = overpass(query)
    if j is None:
        return {}
    needed = set(anchors)

    # Gather all sampled points per ref across the state's ways.
    by_ref: dict[str, list[tuple[float, float]]] = {}
    for w in j["elements"]:
        if w["type"] != "way" or "geometry" not in w:
            continue
        canons = {canon_highway(part, state) for part in w["tags"].get("ref", "").split(";")}
        canons &= needed
        if not canons:
            continue
        pts = sample_way([(g["lat"], g["lon"]) for g in w["geometry"]])
        for ref in canons:
            by_ref.setdefault(ref, []).extend(pts)

    # The snap only needs the nearest highway point to each station-city, so
    # keep just that per (ref, anchor).  Turns tens of thousands of road
    # points into a handful per station.
    out: dict[str, set[tuple[float, float]]] = {}
    for ref, centroids in anchors.items():
        pts = by_ref.get(ref)
        if not pts:
            continue
        for clat, clon in centroids:
            best, best_d = None, ANCHOR_MI
            for lat, lon in pts:
                d = haversine(clat, clon, lat, lon)
                if d <= best_d:
                    best, best_d = (round(lat, 5), round(lon, 5)), d
            if best is not None:
                out.setdefault(ref, set()).add(best)
    return {ref: list(s) for ref, s in out.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--states", default=",".join(STATES))
    args = ap.parse_args()
    states = [s.strip().upper() for s in args.states.split(",") if s.strip()]

    os.makedirs(CACHE_DIR, exist_ok=True)
    anchors_all = anchors_by_state()
    combined: dict[str, list[tuple[float, float]]] = {}

    for i, st in enumerate(states, 1):
        cache = os.path.join(CACHE_DIR, f"{st}.csv")
        if os.path.exists(cache):
            with open(cache, newline="") as f:
                rows = list(csv.reader(f))
            for ref, lat, lon in rows:
                combined.setdefault(ref, []).append((float(lat), float(lon)))
            print(f"[{i}/{len(states)}] {st}: {len(rows)} points (cached)")
            continue

        anchors = anchors_all.get(st, {})
        if not anchors:
            open(cache, "w").close()
            print(f"[{i}/{len(states)}] {st}: no referenced routes")
            continue

        print(f"[{i}/{len(states)}] {st}: fetching {len(anchors)} refs...", flush=True)
        data = fetch_state(st, anchors)
        if data:
            with open(cache, "w", newline="") as f:
                wr = csv.writer(f)
                for ref, pts in data.items():
                    for lat, lon in pts:
                        wr.writerow([ref, lat, lon])
            for ref, pts in data.items():
                combined.setdefault(ref, []).extend(pts)
            n = sum(len(p) for p in data.values())
        else:
            print(f"[{i}/{len(states)}] {st}: FAILED -- retry on rerun", file=sys.stderr)
            n = 0
        print(f"[{i}/{len(states)}] {st}: {n} points", flush=True)
        time.sleep(2)

    with open(OUT, "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["ref", "lat", "lon"])
        for ref, pts in sorted(combined.items()):
            for lat, lon in pts:
                wr.writerow([ref, round(lat, 5), round(lon, 5)])
    total = sum(len(p) for p in combined.values())
    print(f"\nWrote {total} points across {len(combined)} refs to {os.path.relpath(OUT)}")


if __name__ == "__main__":
    main()
