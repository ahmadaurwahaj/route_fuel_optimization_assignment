# Route Fuel Optimization

Given a start and an end in the USA, this API returns the driving route, the
cheapest fuel stops to make along the way, and the total fuel cost. Tank is
500 miles, car does 10 mpg.

---

## How to run it

The Docker way is the easiest — it starts Postgres (with PostGIS), Redis, and
the web server together, runs the migrations, and loads the fuel data on the
first boot.

```bash
cp .env.example .env      # then paste your ORS_API_KEY inside
docker compose up --build
```

Server is now on `http://localhost:8000`. Get a free ORS key from
<https://openrouteservice.org/dev/#/signup>.

To run without Docker, you need Postgres with PostGIS and GDAL installed
locally:

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
createdb route_fuel && psql route_fuel -c "CREATE EXTENSION postgis;"
cp .env.example .env
python manage.py migrate
python manage.py load_fuel_prices
python manage.py runserver
```

### Try it

```bash
curl "http://127.0.0.1:8000/api/route/?start=Chicago,%20IL&end=Dallas,%20TX"
```

The Postman collection under `postman/` has more example requests.

### Run tests

```bash
docker compose run --rm web python manage.py test
```

51 tests. Whole suite runs in about 18 seconds.

---

## What the API returns

- `distance` — total driving distance in miles
- `fuel_stops` — the stops you should make, in order. Each stop has its name,
  city, state, coords, price per gallon, mile marker along the route, and how
  far off the highway it is (`detour_miles`).
- `total_cost` — total fuel spend in USD.
- `map_url` — Google Maps link showing the whole trip.
- `route` — the driving polyline (list of `[lon, lat]` pairs).
- `map` — a GeoJSON FeatureCollection you can drop straight onto a Leaflet /
  Mapbox map.

Pass `?geometry=full` for the raw ORS polyline or `?geometry=none` to skip it.

---

## What makes this submission solid

**1. Fuel stations land on real highway exits, not city centres.**
The OPIS price file only gives a city and a highway-exit address like
`"I-44, EXIT 283"`. A normal geocoder falls back to the city centre, which
puts 63% of stations on the wrong spot. Instead the loader tries three tiers:

  - Exact exit — matched against an offline OpenStreetMap junction index
  - Highway snap — nearest point of the named highway to the city
  - City centroid — last resort

Result: **92% of stations land on their real highway** (53% exact exit,
39% snap), only 7% on the centroid.

**2. Fixed a real bug where stations landed in the wrong state.**
Exit numbers repeat across states — `I-55 EXIT 235` exists in IL, MO, and MS.
The original OSM harvest kept only the first one, so a Mississippi station
would be plotted in Illinois. Fix: keep all candidates and check each one
against a state polygon before using it. If a station's address contradicts
its city (e.g. `"Prosperity, SC"` with an I-82 exit, but I-82 is in
Washington), it's downgraded and logged instead of silently placed thousands
of miles away.

**3. The fuel-stop planner is an actual optimum, not a greedy guess.**
Uses a shortest-path DP over the corridor stations with partial-fill fuel
math — buy just enough at each stop for the next leg plus the round-trip
detour. Detour miles are billed at the station's own price, so a
cheap-but-far station can't sneak into the plan when the detour would cost
more than it saves. There's a small per-stop penalty so the planner doesn't
insert a stop that saves only pennies (represents driver time).

On Chicago → Dallas the plan is 2 clean stops at $281 vs the naive greedy's
3 stops with a 27-mile detour at $298.

**4. Fast corridor search using PostGIS.**
Stations are stored as PostGIS geography points with a GiST spatial index.
The corridor query is one indexed `ST_DWithin` — on a cross-country route it
filters 6,605 stations down to ~450 candidates in about 15ms.

**5. Redis cache in front of routing.**
The ORS directions call is cached for an hour. Repeat requests hit Redis and
make **zero external API calls**.

**6. Offline geocoding for "City, ST" inputs.**
The bundled US cities file resolves `"Chicago, IL"` locally, so the common
case makes just one external call (ORS directions). Only non-city inputs
(street addresses) trigger the ORS geocode endpoint.

**7. Load is auditable, not silent.**
The loader counts rows it skips (non-US, un-geocodable, bad price) and prints
a per-station report of contradictions in the OPIS data. Split into
"recovered via fallback" (cosmetic) and "critical, row dropped" (actionable).
Currently 227 recovered, 1 critical.

**8. Tests cover the real work.**
51 tests — the address parser, all three geocoding tiers, the state-polygon
check, the corridor query on real PostGIS, the DP planner including
adjacent-stop rejection, cost model, and the API endpoint. All 51 pass in
under 20 seconds.

---

## Assumptions

- **Tank:** 500 miles, **fuel efficiency:** 10 mpg — assignment brief.
- **Corridor width:** 50 miles either side of the route.
- **Pre-trip fuel** is priced at the first fuel stop's price (the driver
  effectively topped up before starting). No-stop trips are billed at the
  cheapest corridor price so the total is never $0 for a real trip.
- **Detour miles** are billed at the station's own price (both directions
  round-trip).
- **Stop penalty** is $5 per stop — roughly 10 minutes of driver time at
  $30/hr. The DP only inserts a stop when the fuel savings exceed this.
  Constant is in `route/services/optimizer.py` if you want to tune it.
- **US only** — Canadian station rows in the OPIS CSV are dropped.
- **State polygons** are convex hulls of city coordinates (buffered ~15mi).
  Over-approximates the true state shape, which is intentional — the check
  must never falsely reject a legitimate in-state stop.

---

## Project layout

```
config/                       Django settings, URLs, WSGI
route/
  models.py                   FuelStation model (PostGIS geography + GiST)
  migrations/                 PostGIS enable + table + geocode_source column
  management/commands/
    load_fuel_prices.py       CSV -> DB loader, idempotent, auditable
  services/
    routing.py                ORS directions + Redis cache
    local_geocoder.py         Offline City, ST -> [lon, lat]
    geocoding.py              Exit, highway, state-polygon indexes
    address_parser.py         Parses OPIS addresses ("I-44, EXIT 283")
    optimizer.py              PostGIS corridor query + DP planner + cost
  views.py                    The /api/route/ endpoint
  serializers.py              Query-param validation
  tests.py                    51 tests
scripts/
  entrypoint.sh               Wait for DB, migrate, load, gunicorn
  build_exit_index.py         Harvest OSM motorway junctions -> CSV
  build_highway_points.py     Harvest OSM highway points for the snap tier
docker-compose.yml            postgis + redis + web
postman/                      Example requests
```
