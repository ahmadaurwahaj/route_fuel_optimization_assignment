"""
Fuel-stop optimizer.

- ``_build_route_candidates`` runs one indexed PostGIS query (ST_DWithin on the
  GiST index) for corridor stations, each tagged with its along-route mile
  (ST_LineLocatePoint) and off-route detour (ST_Distance).
- ``_plan_optimal_stops`` selects the cost-optimal subset of stops via a
  shortest-path DP over the candidate list, with partial-fill semantics:
  each stop buys just enough fuel to reach the next stop plus its round-trip
  detour. Falls back to a best-effort greedy if the trip is infeasible with
  the available corridor stations.
- ``_calculate_total_cost`` prices each leg at the stop it departs from,
  since fuel is bought before it is burned.

MAX_RANGE_MILES and MPG match the assignment (500-mile tank, 10 mpg).
"""

from urllib.parse import urlencode

from django.contrib.gis.db.models import PointField
from django.contrib.gis.db.models.functions import Distance, LineLocatePoint
from django.contrib.gis.geos import LineString
from django.contrib.gis.measure import D
from django.db.models.functions import Cast

from route.models import FuelStation

MAX_RANGE_MILES = 500.0
MPG = 10.0
SEARCH_RADIUS_MILES = 50.0

# Per-stop cost added by the DP so it only inserts an extra stop when the
# fuel savings exceed it. ~10 minutes of driver time at $30/hr covers the
# real-world overhead of pulling off, filling up, and getting back on route.
# Set to 0.0 for strict cost-minimization -- may pick adjacent stops that
# save only pennies. Not included in the total_cost reported to the user;
# purely a selection heuristic.
STOP_PENALTY_USD = 5.0


def build_trip_plan(route_data: dict) -> dict:
    """Turn routing output into the trip plan (stops, cost, map_url, route)."""
    geometry: list[list[float]] = route_data["geometry"]
    total_distance: float = route_data["distance_miles"]
    start_coords: list[float] = route_data["start_coords"]
    end_coords: list[float] = route_data["end_coords"]
    start_query: str = route_data.get("start_query") or _coord_str(start_coords)
    end_query: str = route_data.get("end_query") or _coord_str(end_coords)

    candidates = _build_route_candidates(geometry, total_distance)
    fuel_stops = _select_fuel_stops(candidates, total_distance)
    reference_price = (
        min(c[2]["price_per_gallon"] for c in candidates) if candidates else None
    )
    total_cost = _calculate_total_cost(
        fuel_stops, total_distance, no_stop_reference_price=reference_price,
    )
    map_url = _build_map_url(start_query, end_query, fuel_stops)

    return {
        "distance": round(total_distance, 2),
        "fuel_stops": fuel_stops,
        "total_cost": round(total_cost, 2),
        "map_url": map_url,
        "route": geometry,
    }


def _build_map_url(
    start_query: str,
    end_query: str,
    fuel_stops: list[dict],
) -> str:
    """
    Google Maps directions link.

    Endpoints use the caller's original query strings ("Chicago, IL") for
    readable labels. Waypoints use raw lat,lng because name-based waypoints
    fail silently on Maps: any single stop the search can't disambiguate
    (common OPIS names like "QUIKTRIP #7203") drops that pin AND prevents
    the whole route from drawing. Coord waypoints always render the route;
    Maps snaps each pin to the nearest POI for display, so the real station
    identity lives in the JSON ``fuel_stops`` array (name/city/state).
    """
    params: dict[str, str] = {
        "api": "1",
        "origin": start_query,
        "destination": end_query,
        "travelmode": "driving",
    }
    if fuel_stops:
        params["waypoints"] = "|".join(
            f"{stop['latitude']},{stop['longitude']}" for stop in fuel_stops
        )
    return "https://www.google.com/maps/dir/?" + urlencode(params)


def _coord_str(coords: list[float]) -> str:
    """Fallback endpoint label when the caller's query string is missing."""
    return f"{coords[1]},{coords[0]}"


def _select_fuel_stops(
    candidates: list[tuple[float, float, dict]],
    total_distance: float,
) -> list[dict]:
    """Empty when the trip fits in one tank; otherwise the planned stops."""
    if not candidates or total_distance <= 0:
        return []
    if total_distance <= MAX_RANGE_MILES:
        return []
    return _plan_optimal_stops(candidates, total_distance)


def _build_route_candidates(
    geometry: list[list[float]],
    total_distance: float,
) -> list[tuple[float, float, dict]]:
    """
    Corridor stations as [(route_mile, detour_miles, station_dict), ...] sorted
    by route distance, from one indexed PostGIS query: ST_DWithin (GiST) filters
    the corridor, ST_LineLocatePoint gives the along-route fraction, ST_Distance
    the detour.
    """
    if not geometry or total_distance <= 0:
        return []

    route = LineString([(lon, lat) for lon, lat in geometry], srid=4326)

    qs = (
        FuelStation.objects.filter(
            location__dwithin=(route, D(mi=SEARCH_RADIUS_MILES))
        )
        .annotate(
            # ST_LineLocatePoint needs geometry args; cast the geography column.
            route_fraction=LineLocatePoint(
                route, Cast("location", PointField(srid=4326, geography=False))
            ),
            detour=Distance("location", route),
        )
        .order_by("route_fraction")
    )

    candidates: list[tuple[float, float, dict]] = []
    for s in qs:
        route_dist = float(s.route_fraction) * total_distance
        detour_mi = s.detour.mi
        candidates.append((route_dist, detour_mi, {
            "name": s.name,
            "city": s.city,
            "state": s.state,
            "latitude": s.location.y,
            "longitude": s.location.x,
            "price_per_gallon": float(s.retail_price),
            "geocode_source": s.geocode_source,
        }))
    return candidates


def _plan_optimal_stops(
    candidates: list[tuple[float, float, dict]],
    total_distance: float,
) -> list[dict]:
    """DP for the cost-optimum; greedy fallback for infeasible corridors."""
    plan = _plan_dp(candidates, total_distance)
    if plan:
        return plan
    return _plan_greedy_best_effort(candidates, total_distance)


def _plan_dp(
    candidates: list[tuple[float, float, dict]],
    total_distance: float,
) -> list[dict]:
    """
    Shortest-path DP over corridor candidates with partial-fill semantics.

    Each candidate is a node. An edge (i, j) exists when the one-hop drive
    from i to j is feasible under the tank constraint:

        detour_i + (position_j - position_i) + detour_j <= MAX_RANGE

    The edge cost is the fuel to cover that leg at station i's price, plus
    station i's own round-trip detour cost (both directions billed at price_i,
    matching the cost model). Every included stop also incurs ``STOP_PENALTY``
    so the DP only adds a stop when the fuel savings actually exceed the
    per-stop overhead.

    Complexity O(n^2) in the number of corridor candidates; n is typically
    < 500 for a cross-country route, so this is well under a millisecond.
    """
    if not candidates or total_distance <= MAX_RANGE_MILES:
        return []

    n = len(candidates)
    positions = [c[0] for c in candidates]
    detours = [c[1] for c in candidates]
    prices = [c[2]["price_per_gallon"] for c in candidates]

    INF = float("inf")
    # f[i] = min cost from arriving at station i to the destination, including
    #        i's own detour and stop-penalty. Pre-trip cost is added separately.
    # parent[i] = next stop's index, or -1 to signal "goes directly to sink".
    f = [INF] * n
    parent: list[int] = [-2] * n

    for i in range(n - 1, -1, -1):
        detour_cost_i = 2.0 * detours[i] * prices[i] / MPG

        # Option A: i is the last stop, drive straight to the destination.
        remaining = total_distance - positions[i]
        if remaining > 0 and detours[i] + remaining <= MAX_RANGE_MILES:
            cost = detour_cost_i + remaining * prices[i] / MPG + STOP_PENALTY_USD
            if cost < f[i]:
                f[i] = cost
                parent[i] = -1

        # Option B: hop to a later station j.
        for j in range(i + 1, n):
            hop = positions[j] - positions[i]
            if hop > MAX_RANGE_MILES:
                break  # sorted by position; further j's are only worse
            if detours[i] + hop + detours[j] > MAX_RANGE_MILES:
                continue  # detours push this j out of range; later j may fit
            if f[j] == INF:
                continue
            cost = detour_cost_i + hop * prices[i] / MPG + f[j] + STOP_PENALTY_USD
            if cost < f[i]:
                f[i] = cost
                parent[i] = j

    # Pick the first stop: minimize (pre-trip cost at that stop's price + f[i]).
    best_first, best_total = -1, INF
    for i in range(n):
        # Source (mile 0, full tank) must reach this stop's pump.
        if positions[i] + detours[i] > MAX_RANGE_MILES:
            continue
        if f[i] == INF:
            continue
        total = positions[i] * prices[i] / MPG + f[i]
        if total < best_total:
            best_total = total
            best_first = i

    if best_first < 0:
        return []  # no feasible complete plan; caller falls back

    stops: list[dict] = []
    cur = best_first
    while cur >= 0:
        pos, det, station = candidates[cur]
        stops.append(_make_stop_dict(station, pos, detour_miles=det))
        cur = parent[cur]
    return stops


def _plan_greedy_best_effort(
    candidates: list[tuple[float, float, dict]],
    total_distance: float,
) -> list[dict]:
    """
    Fallback for corridors with no complete DP path (e.g. a fuel-station gap
    wider than the tank). Runs a lookahead greedy with always-fill semantics
    and returns whatever partial sequence it can build, so the caller still
    sees the corridor's best stops.

    Sorts candidates by an effective per-gallon rate that adds the amortized
    round-trip detour to the raw price, so cheap-but-detoured stations don't
    beat pricier on-route ones on face price alone.
    """
    stops: list[dict] = []
    pos = 0.0
    fuel = MAX_RANGE_MILES
    last_effective = float("-inf")  # first hop: no defer target, pick cheapest

    n = len(candidates)
    i = 0

    def effective(k: int) -> float:
        _, detour, station = candidates[k]
        return station["price_per_gallon"] * (1.0 + 2.0 * detour / MAX_RANGE_MILES)

    while pos + fuel < total_distance:
        while i < n and candidates[i][0] <= pos:
            i += 1
        j = i
        while j < n and candidates[j][0] <= pos + fuel:
            j += 1
        reachable = [
            k for k in range(i, j)
            if (candidates[k][0] - pos) + candidates[k][1] <= fuel
        ]
        if not reachable:
            break

        cheaper = [k for k in reachable if effective(k) < last_effective]
        if cheaper:
            chosen = min(cheaper, key=lambda k: candidates[k][0])
        else:
            chosen = min(reachable, key=effective)

        chosen_pos, chosen_det, chosen_station = candidates[chosen]
        pos = chosen_pos
        fuel = MAX_RANGE_MILES - chosen_det
        stops.append(_make_stop_dict(chosen_station, pos, detour_miles=chosen_det))
        last_effective = effective(chosen)
        i = chosen + 1

    return stops


def _make_stop_dict(
    station: dict,
    distance_from_start: float,
    detour_miles: float = 0.0,
) -> dict:
    """Fuel-stop response shape. ``detour_miles`` is one-way; a round trip is 2x."""
    return {
        "name": station["name"],
        "city": station["city"],
        "state": station["state"],
        "latitude": station["latitude"],
        "longitude": station["longitude"],
        "price_per_gallon": station["price_per_gallon"],
        "distance_from_start": round(distance_from_start, 2),
        "detour_miles": round(detour_miles, 2),
        "geocode_source": station.get("geocode_source", "centroid"),
    }


def _calculate_total_cost(
    fuel_stops: list[dict],
    total_distance: float,
    no_stop_reference_price: float | None = None,
) -> float:
    """
    Total fuel cost. Each leg is priced at the stop it departs from (fuel is
    bought before it's burned): the pre-trip tank at the first stop's price,
    then each stop pays for the leg ahead plus its round-trip detour. A no-stop
    trip is billed at ``no_stop_reference_price`` (the cheapest corridor price),
    or 0 if none is given.
    """
    if total_distance <= 0:
        return 0.0

    if not fuel_stops:
        if no_stop_reference_price is None:
            return 0.0
        return (total_distance / MPG) * no_stop_reference_price

    n = len(fuel_stops)
    first = fuel_stops[0]
    total_cost = (first["distance_from_start"] / MPG) * first["price_per_gallon"]

    for i, stop in enumerate(fuel_stops):
        next_mile = fuel_stops[i + 1]["distance_from_start"] if i + 1 < n else total_distance
        leg = next_mile - stop["distance_from_start"]
        billable_miles = leg + 2 * stop.get("detour_miles", 0.0)
        if billable_miles > 0:
            total_cost += (billable_miles / MPG) * stop["price_per_gallon"]

    return total_cost
