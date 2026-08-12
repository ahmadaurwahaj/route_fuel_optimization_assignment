"""
Build route/data/us_highway_exits.csv (highway,exit,lat,lon) from OSM
motorway-junction nodes, associated to their parent interstate. One-time,
offline; the output is vendored so the loader never hits the network.

Run:  python scripts/build_exit_index.py [--states MO,KS]
"""

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

OUT = os.path.join(os.path.dirname(__file__), "..", "route", "data", "us_highway_exits.csv")
CACHE_DIR = os.path.join(os.path.dirname(__file__), "..", ".exit_cache")

# Public Overpass mirrors, tried in order per request.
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


def canon_highway(ref: str) -> str:
    """'I 44' -> 'I44', 'US 71' -> 'US71'.  Strips spaces/hyphens, uppercases."""
    return re.sub(r"[\s\-]", "", ref).upper()


def overpass(query: str) -> dict | None:
    data = urllib.parse.urlencode({"data": query}).encode()
    for ep in MIRRORS:
        try:
            req = urllib.request.Request(
                ep, data=data,
                headers={"User-Agent": "route-fuel-optimization/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=200) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001 -- try the next mirror
            print(f"    mirror {ep.split('/')[2]} failed: {type(e).__name__}", file=sys.stderr)
            time.sleep(3)
    return None


def fetch_state(state: str) -> dict[tuple[str, str], tuple[float, float]]:
    query = f"""
    [out:json][timeout:180];
    area["ISO3166-2"="US-{state}"][admin_level=4]->.a;
    way(area.a)[highway=motorway][ref]->.w;
    (.w; node(w.w)[highway=motorway_junction][ref];);
    out body;
    """
    j = overpass(query)
    if j is None:
        return {}

    nodes = {e["id"]: e for e in j["elements"] if e["type"] == "node"}
    exits: dict[tuple[str, str], tuple[float, float]] = {}
    for w in (e for e in j["elements"] if e["type"] == "way"):
        for hw in w["tags"].get("ref", "").split(";"):  # "I 64;US 40" -> two
            hw = canon_highway(hw)
            if not hw:
                continue
            for nid in w.get("nodes", []):
                n = nodes.get(nid)
                if not n:
                    continue
                exit_ref = n["tags"].get("ref", "").strip().upper()
                if exit_ref:
                    exits.setdefault((hw, exit_ref), (n["lat"], n["lon"]))
    return exits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--states", default=",".join(STATES))
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()
    states = [s.strip().upper() for s in args.states.split(",") if s.strip()]

    os.makedirs(CACHE_DIR, exist_ok=True)
    # (hw, ex) -> list of (lat, lon). Exit numbers repeat across states (I-55
    # has an "exit 235" in IL, MO and MS), so all candidates must survive --
    # ExitIndex.lookup disambiguates by picking the one nearest the anchor.
    combined: dict[tuple[str, str], list[tuple[float, float]]] = {}

    for i, st in enumerate(states, 1):
        cache = os.path.join(CACHE_DIR, f"{st}.csv")
        if os.path.exists(cache):
            with open(cache, newline="") as f:
                rows = list(csv.reader(f))
            for hw, ex, lat, lon in rows:
                combined.setdefault((hw, ex), []).append((float(lat), float(lon)))
            print(f"[{i}/{len(states)}] {st}: {len(rows)} exits (cached)")
            continue

        print(f"[{i}/{len(states)}] {st}: fetching...", flush=True)
        exits = fetch_state(st)
        # Every state has motorway junctions -- an empty result means all
        # mirrors failed.  Don't cache it, so a rerun retries the state.
        if exits:
            with open(cache, "w", newline="") as f:
                wr = csv.writer(f)
                for (hw, ex), (lat, lon) in exits.items():
                    wr.writerow([hw, ex, lat, lon])
        else:
            print(f"[{i}/{len(states)}] {st}: FAILED (all mirrors) -- will retry on rerun",
                  file=sys.stderr, flush=True)
        for k, v in exits.items():
            combined.setdefault(k, []).append(v)
        print(f"[{i}/{len(states)}] {st}: {len(exits)} exits", flush=True)
        time.sleep(2)

    total = 0
    with open(args.out, "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["highway", "exit", "lat", "lon"])
        for (hw, ex), coords in sorted(combined.items()):
            for lat, lon in coords:
                wr.writerow([hw, ex, lat, lon])
                total += 1
    print(f"\nWrote {total} exits ({len(combined)} unique keys) to {os.path.relpath(args.out)}")


if __name__ == "__main__":
    main()
