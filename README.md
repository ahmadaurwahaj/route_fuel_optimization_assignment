# Route Fuel Optimization

You give this API a start and an end in the USA.

It gives you back the driving route, the cheapest gas stops to make along the
way, and the total fuel cost.

The car has a 500 mile tank and does 10 miles per gallon.


## Run it

You need Docker. That is all.

```bash
cp .env.example .env
```

Open `.env` and paste your ORS API key. Get one for free at
[openrouteservice.org](https://openrouteservice.org/dev/#/signup).

```bash
docker compose up --build
```

The server is now running at `http://localhost:8000`.

Docker starts Postgres (with PostGIS), Redis, and the web server together. On
the first boot it runs the migrations and loads the fuel prices. That takes
about a minute.


## Try it

```bash
curl "http://127.0.0.1:8000/api/route/?start=Chicago,%20IL&end=Dallas,%20TX"
```

There is a Postman collection in the `postman/` folder with more examples.


## Run the tests

```bash
docker compose run --rm web python manage.py test
```

52 tests. They finish in about 18 seconds.


## What comes back

The JSON response has these fields.

- `distance` is the driving distance in miles.
- `fuel_stops` is the list of stops to make, in order. Each stop has the
  station name, city, state, coordinates, price per gallon, how many miles
  into the trip it is, and how far off the highway it sits.
- `total_cost` is the total fuel bill in USD.
- `map_url` is a Google Maps link that shows the whole trip.
- `route` is the driving polyline as a list of `[lon, lat]` points.
- `map` is a GeoJSON FeatureCollection you can drop straight into Leaflet or
  Mapbox.

If you want the raw polyline, add `?geometry=full`. If you want no polyline
at all, add `?geometry=none`.




## "Why this proposal meets all key expectations


### 1. Stations land on real highway exits, not city centres

The OPIS price file only gives a city and a highway exit address like
`"I-44, EXIT 283"`. A normal geocoder falls back to the city centre, which
puts most stations in the wrong spot.

The loader tries three things instead, in order:

1. The exact exit, matched against an offline OpenStreetMap junction index.
2. The highway itself, snapped to the nearest point of the named road.
3. The city centre, as a last resort.

Result: 92% of stations land on their real highway. Only 7% fall back to the
city centre.


### 2. A real bug where stations landed in the wrong state, now fixed

Exit numbers repeat across states. `I-55 EXIT 235` exists in Illinois,
Missouri, and Mississippi.

The first version of the loader kept only the first match, so a Mississippi
station ended up plotted in Illinois. The fix: keep every candidate and
check each one against the state polygon before using it.

If a station's address contradicts its city (say `"Prosperity, SC"` with an
I-82 exit, but I-82 is in Washington), the loader downgrades the placement
and logs it. Nothing gets silently dropped thousands of miles away.


### 3. The fuel stop planner is a real optimum, not a greedy guess

The planner uses a shortest-path DP over the stations on the corridor. Each
stop buys just enough fuel for the next leg plus the round-trip detour. So a
cheap-but-far station cannot sneak in when the detour would cost more than
it saves.

There is a small per-stop penalty in the DP so it does not add a stop that
saves only pennies (this represents the driver's time).

On Chicago to Dallas the planner picks 2 stops for $281. A naive greedy
picks 3 stops with a 27 mile detour for $298.


### 4. Fast corridor search using PostGIS

Stations sit in a PostGIS geography column with a GiST spatial index. The
corridor query is one indexed `ST_DWithin`. On a cross country route it
filters 6,605 stations down to about 450 candidates in around 15ms.


### 5. Redis cache in front of the routing call

The ORS directions call is cached for an hour. Repeat requests hit Redis and
make zero external API calls.


### 6. Offline geocoding for "City, ST" inputs

The bundled US cities file resolves inputs like `"Chicago, IL"` locally. So
the common case makes just one external call (the ORS directions call).
Only street addresses trigger the ORS geocode endpoint.


### 7. The loader is auditable, not silent

It counts every row it skips (non-US, cannot geocode, bad price) and prints
a per-station report of contradictions in the OPIS data. The report is
split into "recovered via fallback" (cosmetic) and "critical, row dropped"
(actionable). Currently 227 recovered and 1 critical.


### 8. Tests cover the real work

52 tests. They cover the address parser, all three geocoding tiers, the
state-polygon check, the corridor query on real PostGIS, the DP planner
including adjacent-stop rejection, the cost model, and the API endpoint.
All 52 pass in under 20 seconds.


## Assumptions I made

**Tank size** is 500 miles and **fuel efficiency** is 10 mpg. Straight from
the assignment.

**Corridor width** is 50 miles either side of the route.

**Pre-trip fuel** is priced at the first stop's price. The idea is that the
driver topped up at that station's price before leaving. For trips that fit
in one tank, the total is billed at the cheapest price in the corridor so the
number is never zero for a real trip.

**Detour miles** are billed at the station's own price (both directions,
round trip).

**Stop penalty** is $5 per stop. That is roughly 10 minutes of driver time
at $30/hour. The DP only adds a stop when the fuel savings clear this. The
constant lives in `route/services/optimizer.py` if you want to tune it.

**US only.** Canadian rows in the OPIS CSV are dropped.

**State polygons** are convex hulls of city coordinates, buffered by about
15 miles. This over-approximates the true state shape on purpose. The check
must never falsely reject a legitimate in-state stop.


## Project layout

```
config/                       Django settings, URLs, WSGI
route/
  models.py                   FuelStation model (PostGIS geography + GiST)
  migrations/                 PostGIS enable + table + geocode_source column
  management/commands/
    load_fuel_prices.py       CSV loader, idempotent, auditable
  services/
    routing.py                ORS directions + Redis cache
    local_geocoder.py         Offline "City, ST" resolver
    geocoding.py              Exit, highway, and state-polygon indexes
    address_parser.py         Parses OPIS addresses like "I-44, EXIT 283"
    optimizer.py              Corridor query + DP planner + cost model
  views.py                    The /api/route/ endpoint
  serializers.py              Query-param validation
  tests.py                    52 tests
scripts/
  entrypoint.sh               Wait for DB, migrate, load, then gunicorn
  build_exit_index.py         Harvest OSM motorway junctions into a CSV
  build_highway_points.py     Harvest OSM highway points for the snap tier
docker-compose.yml            postgis + redis + web
postman/                      Example requests
```
