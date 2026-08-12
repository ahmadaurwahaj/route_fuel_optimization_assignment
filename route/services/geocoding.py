"""
Offline geocoding for OPIS truck stops.

The price CSV has no coordinates -- only City/State and a highway-exit
address ("I-44, EXIT 283 & US-69").  Stations are placed with a three-tier
strategy, best first, so most land on their real highway rather than a city
centre:

  1. exact exit   -- OSM interchanges for (highway, exit), filtered to those
                     inside the labeled state.                          [ExitIndex]
  2. highway snap -- nearest point of the named highway to the city:
                     for interstates, the nearest exit on that route;
                     for US/state routes, the nearest sampled highway point.
  3. centroid     -- the city centre, last resort.

``StatePolygonIndex`` (rough convex-hull polygons built from the city index)
provides the state-containment check that keeps exit numbers from binding
across state lines -- I-55 has an "exit 235" in IL, MO and MS.

All lookups are offline against vendored datasets, so the loader makes no
network calls.
"""

import csv
import math
import re
from pathlib import Path


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


def canon_highway(ref: str, state: str = "") -> str:
    """
    Canonicalise a highway ref so OPIS and OSM forms match.

    'I-44'->'I44', 'US 71'->'US71'.  Generic state routes ('SR-13', 'SH-13')
    are rewritten to the state-prefixed form OSM uses ('GA13' in Georgia), so
    an OPIS "SR13" in GA matches OSM's "GA 13".
    """
    raw = re.sub(r"[\s\-]", "", ref).upper()
    m = re.match(r"([A-Z]+)(\d+[A-Z]?)$", raw)
    if not m:
        return raw
    prefix, num = m.group(1), m.group(2)
    if prefix in {"SR", "SH", "STATE", "ST", "RT", "ROUTE"} and state:
        prefix = state.upper()
    return f"{prefix}{num}"


def _nearest(points: list[tuple[float, float]], lat: float, lon: float,
             max_mi: float) -> tuple[float, float] | None:
    best, best_d = None, max_mi
    for plat, plon in points:
        d = haversine_miles(lat, lon, plat, plon)
        if d <= best_d:
            best, best_d = (plat, plon), d
    return best


def load_city_coords(path: Path) -> dict[tuple[str, str], tuple[float, float]]:
    """Maps (city_lower, state_abbr_upper) -> (lat, lon)."""
    coords: dict[tuple[str, str], tuple[float, float]] = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            city = row.get("city", "").strip().lower()
            state = row.get("state_id", "").strip().upper()
            try:
                coords[(city, state)] = (float(row["lat"]), float(row["lng"]))
            except (ValueError, KeyError):
                continue
    return coords


class ExitIndex:
    """
    OSM motorway-junction lookup. ``lookup`` returns every candidate (lat, lon)
    for a (highway, exit_ref), falling back to the exit's numeric prefix so
    OPIS "283" hits OSM's "283A". Exit numbers repeat across states -- I-55
    has an "exit 235" in IL, MO, and MS -- so returning a list is the honest
    contract; the loader disambiguates by state containment (see
    ``StatePolygonIndex``). ``nearest`` snaps to the closest exit on a named
    highway; used by the highway-snap fallback tier.
    """

    def __init__(self) -> None:
        self._exact: dict[tuple[str, str], list[tuple[float, float]]] = {}
        self._by_num: dict[tuple[str, str], list[tuple[float, float]]] = {}
        self._by_highway: dict[str, list[tuple[float, float]]] = {}

    @classmethod
    def load(cls, path: Path) -> "ExitIndex":
        idx = cls()
        if not Path(path).exists():
            return idx
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    hw = row["highway"].strip().upper()
                    ex = row["exit"].strip().upper()
                    lat, lon = float(row["lat"]), float(row["lon"])
                except (KeyError, ValueError):
                    continue
                idx._exact.setdefault((hw, ex), []).append((lat, lon))
                num = re.match(r"\d+", ex)
                if num:
                    idx._by_num.setdefault((hw, num.group()), []).append((lat, lon))
                idx._by_highway.setdefault(hw, []).append((lat, lon))
        return idx

    def lookup(self, highway: str, exit_ref: str) -> list[tuple[float, float]]:
        """Return every OSM interchange matching (highway, exit_ref)."""
        hits = list(self._exact.get((highway, exit_ref)) or [])
        if not hits:
            num = re.match(r"\d+", exit_ref)
            if num:
                hits = list(self._by_num.get((highway, num.group())) or [])
        return hits

    def nearest(self, highways: list[str], lat: float, lon: float,
                max_mi: float = 40.0) -> tuple[float, float] | None:
        pts = [p for hw in highways for p in self._by_highway.get(hw, [])]
        return _nearest(pts, lat, lon, max_mi) if pts else None


class StatePolygonIndex:
    """
    Rough per-state polygons -- convex hull of every city in a state, buffered
    ~15 mi so border-adjacent stations aren't falsely rejected. Answers "is
    this coord actually in state X?" without the magic-number distance
    thresholds an earlier version used.

    Convex hull over-approximates the true shape (FL's hull swallows part of
    the Gulf; TX's hull touches NM). That direction is intentional: the check
    must never falsely reject a legitimate in-state placement. False accepts
    on hull overhang are harmless because the caller only proposes coords
    that came from the exit index -- i.e. real motorway junctions.
    """

    # ~15 mi in degrees. Small enough that IL and MO polygons don't bleed
    # into each other; large enough that a station on the state line is kept.
    _BUFFER_DEG = 0.22

    def __init__(self) -> None:
        self._polys: dict[str, object] = {}  # state -> GEOSGeometry

    @classmethod
    def from_cities(cls, cities_csv: Path) -> "StatePolygonIndex":
        # Local import: keeps this module usable from plain scripts that
        # don't have Django settings configured.
        from django.contrib.gis.geos import MultiPoint, Point

        by_state: dict[str, list[tuple[float, float]]] = {}
        if Path(cities_csv).exists():
            with open(cities_csv, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    st = row.get("state_id", "").strip().upper()
                    try:
                        lat, lon = float(row["lat"]), float(row["lng"])
                    except (KeyError, ValueError):
                        continue
                    if st:
                        by_state.setdefault(st, []).append((lat, lon))

        idx = cls()
        for st, pts in by_state.items():
            if len(pts) < 3:  # convex_hull needs at least 3 points
                continue
            mp = MultiPoint(*[Point(lon, lat, srid=4326) for lat, lon in pts])
            idx._polys[st] = mp.convex_hull.buffer(cls._BUFFER_DEG)
        return idx

    def contains(self, state: str, lat: float, lon: float) -> bool:
        """True iff (lat, lon) falls inside state's buffered convex hull."""
        from django.contrib.gis.geos import Point

        poly = self._polys.get(state.upper())
        if poly is None:
            return True  # unknown state -- don't drop rows on missing data
        return poly.contains(Point(lon, lat, srid=4326))


class HighwayPointIndex:
    """
    Sampled points along US/state highways (built by build_highway_points.py),
    keyed by the state-aware canonical ref.  ``nearest`` snaps a station to the
    closest point of one of its named routes near the city.
    """

    def __init__(self) -> None:
        self._by_ref: dict[str, list[tuple[float, float]]] = {}

    @classmethod
    def load(cls, path: Path) -> "HighwayPointIndex":
        idx = cls()
        if not Path(path).exists():
            return idx
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    ref = row["ref"].strip().upper()
                    lat, lon = float(row["lat"]), float(row["lon"])
                except (KeyError, ValueError):
                    continue
                idx._by_ref.setdefault(ref, []).append((lat, lon))
        return idx

    def nearest(self, refs: list[str], lat: float, lon: float,
                max_mi: float = 25.0) -> tuple[float, float] | None:
        pts = [p for r in refs for p in self._by_ref.get(r, [])]
        return _nearest(pts, lat, lon, max_mi) if pts else None
