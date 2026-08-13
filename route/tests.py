from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase
from rest_framework import status

from route.models import FuelStation
from route.services import optimizer, routing
from route.services.address_parser import parse_address
from route.services.geocoding import (
    ExitIndex,
    HighwayPointIndex,
    StatePolygonIndex,
    canon_highway,
)


def _station(opis, lon, lat, price, name="STATION", city="City", state="MO"):
    return FuelStation(
        opis_id=opis, name=name, address="", city=city, state=state,
        retail_price=Decimal(str(price)), location=Point(lon, lat, srid=4326),
    )


# ---------------------------------------------------------------------------
# Pure planner / cost / map-url logic -- no database needed.
# ---------------------------------------------------------------------------
class PlannerTests(SimpleTestCase):
    """The lookahead planner and cost model operate on plain tuples/dicts."""

    def test_build_map_url_no_stops(self):
        url = optimizer._build_map_url("New York, NY", "Los Angeles, CA", [])
        self.assertIn("https://www.google.com/maps/dir/", url)
        self.assertNotIn("waypoints", url)
        self.assertIn("origin=New+York%2C+NY", url)
        self.assertIn("destination=Los+Angeles%2C+CA", url)

    def test_build_map_url_uses_named_endpoints_and_coord_waypoints(self):
        stop = {"name": "PILOT #123", "city": "Concordia", "state": "MO",
                "latitude": 38.98, "longitude": -93.57,
                "price_per_gallon": 3.10, "distance_from_start": 400.0,
                "detour_miles": 0.0, "geocode_source": "exit"}
        url = optimizer._build_map_url("Chicago, IL", "Dallas, TX", [stop])
        # Endpoints carry the caller's original query so the map labels them
        # as "Chicago, IL" instead of an arbitrary POI Maps would snap to.
        self.assertIn("origin=Chicago%2C+IL", url)
        self.assertIn("destination=Dallas%2C+TX", url)
        # Waypoints stay coord-based -- name-based waypoints fail silently on
        # unresolved OPIS names and prevent the whole route from drawing.
        self.assertIn("waypoints=38.98%2C-93.57", url)

    def test_optimal_plan_prefers_cheaper_lookahead(self):
        """Skip an expensive early station when a cheaper one is reachable."""
        expensive = {"name": "EXPENSIVE", "city": "A", "state": "XX",
                     "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 5.00}
        cheap = {"name": "CHEAP", "city": "B", "state": "XX",
                 "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 2.00}
        candidates = [(100.0, 0.0, expensive), (400.0, 0.0, cheap)]

        stops = optimizer._plan_optimal_stops(candidates, total_distance=800.0)

        self.assertGreaterEqual(len(stops), 1)
        self.assertEqual(stops[0]["name"], "CHEAP")

    def test_optimal_plan_fills_at_only_reachable_station(self):
        only_option = {"name": "ONLY", "city": "A", "state": "XX",
                       "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 4.50}
        candidates = [(450.0, 0.0, only_option)]

        stops = optimizer._plan_optimal_stops(candidates, total_distance=900.0)

        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["name"], "ONLY")
        self.assertEqual(stops[0]["distance_from_start"], 450.0)

    def test_optimal_plan_rejects_detour_that_costs_more_than_it_saves(self):
        """
        A cheap far-detour station must not beat a slightly-pricier on-route
        one. The DP prices detour miles at the station's own price, so a
        25 mi detour to $2.90 fuel costs 50 mi round-trip x $2.90 = $14.50,
        which wipes out the $0.10/gal savings across the next leg. Three
        candidates make the 900-mile trip completable through either A or B.
        """
        on_route_A = {"name": "ON_ROUTE_A", "city": "A", "state": "XX",
                      "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 3.00}
        detour_B = {"name": "DETOUR_B", "city": "B", "state": "XX",
                    "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 2.90}
        on_route_C = {"name": "ON_ROUTE_C", "city": "C", "state": "XX",
                      "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 3.00}
        candidates = [(200.0, 0.0, on_route_A),
                      (200.0, 25.0, detour_B),
                      (600.0, 0.0, on_route_C)]

        stops = optimizer._plan_optimal_stops(candidates, total_distance=900.0)
        names = [s["name"] for s in stops]

        self.assertIn("ON_ROUTE_A", names)
        self.assertIn("ON_ROUTE_C", names)
        self.assertNotIn("DETOUR_B", names)

    def test_dp_skips_adjacent_stop_when_savings_below_stop_penalty(self):
        """
        The DP should not insert an intermediate stop whose fuel savings are
        below STOP_PENALTY_USD. Fixes the Nebraska-cluster output where the
        greedy hopped through every marginally-cheaper station along a chain
        of decreasing prices.

        Setup: 1200-mile trip. FIRST at mile 500 is the only source-reachable
        candidate, so it's forced. MID at mile 520 is only 1c/gal cheaper --
        adding it would save ~$0.48 on the leg to FAR, well under the $5
        stop penalty.
        """
        first = {"name": "FIRST", "city": "A", "state": "XX",
                 "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 3.00}
        mid = {"name": "MID", "city": "B", "state": "XX",
               "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 2.99}
        far = {"name": "FAR", "city": "C", "state": "XX",
               "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 3.00}
        candidates = [(500.0, 0.0, first),
                      (520.0, 0.0, mid),
                      (1000.0, 0.0, far)]

        stops = optimizer._plan_optimal_stops(candidates, total_distance=1200.0)
        names = [s["name"] for s in stops]

        self.assertIn("FIRST", names)
        self.assertIn("FAR", names)
        self.assertNotIn("MID", names)

    def test_detour_excludes_out_of_range_station(self):
        """Detour fuel cost can push an on-route station out of reach."""
        unreachable = {"name": "TOO_FAR", "city": "A", "state": "XX",
                       "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 1.00}
        reachable = {"name": "OK", "city": "B", "state": "XX",
                     "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 3.00}
        # 480 on-route + 40 detour = 520 > 500 tank -> cheap one unreachable.
        candidates = [(480.0, 40.0, unreachable), (490.0, 5.0, reachable)]

        stops = optimizer._plan_optimal_stops(candidates, total_distance=900.0)

        self.assertGreaterEqual(len(stops), 1)
        self.assertEqual(stops[0]["name"], "OK")

    def test_cost_calc_uses_reference_price_when_no_stops(self):
        cost = optimizer._calculate_total_cost(
            fuel_stops=[], total_distance=200.0, no_stop_reference_price=3.00)
        self.assertAlmostEqual(cost, 60.00, places=2)  # 200/10 * 3

    def test_cost_calc_no_stops_no_reference_returns_zero(self):
        cost = optimizer._calculate_total_cost([], total_distance=200.0)
        self.assertEqual(cost, 0.0)

    def test_cost_calc_bills_round_trip_detour(self):
        stops = [{"name": "S", "city": "A", "state": "XX",
                  "latitude": 0.0, "longitude": 0.0, "price_per_gallon": 3.00,
                  "distance_from_start": 400.0, "detour_miles": 20.0}]
        # (400 pre-trip + 200 leg-ahead + 40 round-trip detour) / 10 * 3 = 192
        cost = optimizer._calculate_total_cost(stops, total_distance=600.0)
        self.assertAlmostEqual(cost, 192.00, places=2)

    def test_cost_calc_bills_each_leg_at_departure_price(self):
        """
        Fuel is bought where you fill, so the leg between two stops is priced
        at the FIRST stop (departure), not the one you arrive at.
        """
        stops = [
            {"price_per_gallon": 2.00, "distance_from_start": 200.0, "detour_miles": 0.0},
            {"price_per_gallon": 4.00, "distance_from_start": 500.0, "detour_miles": 0.0},
        ]
        # pre-trip 0->200 @2 = 40; leg 200->500 @2 (bought at stop1) = 60;
        # leg 500->800 @4 (bought at stop2) = 120  => 220.
        # (The old arrival-priced model billed the 200->500 leg at $4 = 280.)
        cost = optimizer._calculate_total_cost(stops, total_distance=800.0)
        self.assertAlmostEqual(cost, 220.00, places=2)


# ---------------------------------------------------------------------------
# Address parsing + exit-index geocoding (pure, no DB).
# ---------------------------------------------------------------------------
class AddressParserTests(SimpleTestCase):

    def test_parses_interstate_exit_and_cross_streets(self):
        p = parse_address("I-44, EXIT 283 & US-69")
        self.assertEqual(p.exit, "283")
        self.assertEqual(p.highways, ["I44", "US69"])  # interstate first

    def test_multiple_interstates(self):
        p = parse_address("I-29 & I-80, EXIT 3")
        self.assertEqual(p.exit, "3")
        self.assertIn("I29", p.highways)
        self.assertIn("I80", p.highways)

    def test_exit_number_not_read_as_highway(self):
        p = parse_address("I-35,  EXIT 271")
        self.assertEqual(p.exit, "271")
        self.assertEqual(p.highways, ["I35"])

    def test_no_exit(self):
        p = parse_address("US-46")
        self.assertIsNone(p.exit)
        self.assertEqual(p.highways, ["US46"])

    def test_lettered_exit(self):
        self.assertEqual(parse_address("I-81, EXIT 273B & SR-703").exit, "273B")


class ExitIndexTests(SimpleTestCase):

    def _index(self):
        idx = ExitIndex()
        idx._exact = {("I44", "283"): [(37.1, -94.5)], ("I8", "119A"): [(32.9, -112.7)]}
        idx._by_num = {("I44", "283"): [(37.1, -94.5)], ("I8", "119"): [(32.9, -112.7)]}
        idx._by_highway = {"I44": [(37.1, -94.5), (38.6, -90.2)]}
        return idx

    def test_exact_match(self):
        self.assertEqual(self._index().lookup("I44", "283"), [(37.1, -94.5)])

    def test_numeric_prefix_matches_split_exit(self):
        # OPIS "119" resolves to OSM's "119A" via the numeric fallback.
        self.assertEqual(self._index().lookup("I8", "119"), [(32.9, -112.7)])

    def test_miss_returns_empty(self):
        self.assertEqual(self._index().lookup("I70", "5"), [])

    def test_returns_all_candidates_for_ambiguous_key(self):
        # I-55 exit 235 exists in IL, MO and MS -- the index must expose
        # every candidate so the loader can pick by state containment.
        idx = ExitIndex()
        idx._exact = {("I55", "235"): [
            (41.5, -89.6),   # Illinois
            (38.5, -90.2),   # Missouri
            (33.9, -89.9),   # Mississippi (Tillatoba area)
        ]}
        self.assertEqual(len(idx.lookup("I55", "235")), 3)

    def test_nearest_snaps_to_closest_exit_on_highway(self):
        # City near the St Louis exit must snap there, not the Joplin one.
        self.assertEqual(self._index().nearest(["I44"], 38.62, -90.19), (38.6, -90.2))

    def test_nearest_respects_max_distance(self):
        # Nothing on I44 within 5 miles of the Pacific.
        self.assertIsNone(self._index().nearest(["I44"], 37.0, -122.0, max_mi=5))


class StatePolygonIndexTests(TestCase):
    """
    Convex-hull-of-cities polygons must accept coords inside their own state
    and reject coords far outside. These tests run against the real vendored
    city index -- if the file drifts, the assertions here catch it.
    """

    @classmethod
    def setUpTestData(cls):
        from django.conf import settings
        cls.idx = StatePolygonIndex.from_cities(settings.US_CITIES_CSV_PATH)

    def test_accepts_coord_inside_labeled_state(self):
        # Chicago is in IL; the IL polygon must contain it.
        self.assertTrue(self.idx.contains("IL", 41.85, -87.65))
        # Dallas / TX.
        self.assertTrue(self.idx.contains("TX", 32.78, -96.80))
        # Tillatoba / MS -- the bug that started this whole thread.
        self.assertTrue(self.idx.contains("MS", 33.99, -89.87))

    def test_rejects_coord_in_wrong_state(self):
        # An I-55 exit in Illinois must not pass the MS polygon check.
        self.assertFalse(self.idx.contains("MS", 41.11, -88.40))
        # An I-82 exit in Washington must not pass the SC polygon check.
        self.assertFalse(self.idx.contains("SC", 46.27, -119.91))
        # An I-475 exit in Ohio must not pass the GA polygon check.
        self.assertFalse(self.idx.contains("GA", 41.53, -83.63))

    def test_unknown_state_returns_true_by_default(self):
        # Missing polygon should not silently drop rows -- fall through.
        self.assertTrue(self.idx.contains("ZZ", 40.0, -100.0))


class CanonHighwayTests(SimpleTestCase):

    def test_interstate_and_us_route(self):
        self.assertEqual(canon_highway("I-44"), "I44")
        self.assertEqual(canon_highway("US 71"), "US71")

    def test_generic_state_route_becomes_state_prefixed(self):
        # OPIS "SR13" in Georgia must match OSM's "GA 13".
        self.assertEqual(canon_highway("SR13", "GA"), "GA13")
        self.assertEqual(canon_highway("GA 13", "GA"), "GA13")


class HighwayPointIndexTests(SimpleTestCase):

    def _index(self):
        idx = HighwayPointIndex()
        idx._by_ref = {"US441": [(30.0, -83.0), (31.0, -83.5)]}
        return idx

    def test_snaps_to_nearest_point_on_named_route(self):
        self.assertEqual(self._index().nearest(["US441"], 30.9, -83.4), (31.0, -83.5))

    def test_unknown_ref_returns_none(self):
        self.assertIsNone(self._index().nearest(["SR99"], 30.0, -83.0))


# ---------------------------------------------------------------------------
# PostGIS-backed model + corridor query.
# ---------------------------------------------------------------------------
class CorridorQueryTests(TestCase):
    """The corridor search and full trip plan against real PostGIS rows."""

    @classmethod
    def setUpTestData(cls):
        # A west-east chain along latitude 40, roughly on the test routes.
        cls.stations = [
            _station("s80", -80.0, 40.0, 3.00, name="S80"),
            _station("s84", -84.0, 40.0, 2.50, name="S84"),
            _station("s88", -88.0, 40.0, 2.80, name="S88"),
            _station("s92", -92.0, 40.0, 2.60, name="S92"),
        ]
        FuelStation.objects.bulk_create(cls.stations)

    # Dense polyline along latitude 40 (mimics real ORS output, where the
    # great-circle bulge between adjacent points is negligible).
    LINE_40 = [[float(lon), 40.0] for lon in range(-74, -95, -1)]

    def test_corridor_query_returns_only_nearby_sorted(self):
        """Spatial query returns corridor stations ordered by route position."""
        candidates = optimizer._build_route_candidates(self.LINE_40, total_distance=1060.0)

        names = [c[2]["name"] for c in candidates]
        self.assertEqual(names, ["S80", "S84", "S88", "S92"])  # west-to-east
        # distances must be monotonically increasing along the route.
        dists = [c[0] for c in candidates]
        self.assertEqual(dists, sorted(dists))
        # a station sitting on the (dense) line has a negligible detour.
        self.assertLess(candidates[0][1], 5.0)

    def test_long_route_gets_multiple_stops(self):
        geometry = self.LINE_40
        route_data = {"geometry": geometry, "distance_miles": 1060.0,
                      "start_coords": geometry[0], "end_coords": geometry[-1]}
        res = optimizer.build_trip_plan(route_data)
        self.assertGreaterEqual(len(res["fuel_stops"]), 2)
        self.assertGreater(res["total_cost"], 0.0)

    def test_short_route_no_stop_but_real_cost(self):
        geometry = [[-79.0, 40.0], [-81.0, 40.0]]  # ~100 mi, near S80
        route_data = {"geometry": geometry, "distance_miles": 100.0,
                      "start_coords": geometry[0], "end_coords": geometry[-1]}
        res = optimizer.build_trip_plan(route_data)
        self.assertEqual(res["fuel_stops"], [])
        self.assertGreater(res["total_cost"], 0.0)

    def test_zero_distance_route(self):
        route_data = {"geometry": [[-80.0, 40.0]], "distance_miles": 0.0,
                      "start_coords": [-80.0, 40.0], "end_coords": [-80.0, 40.0]}
        res = optimizer.build_trip_plan(route_data)
        self.assertEqual(res["fuel_stops"], [])
        self.assertEqual(res["total_cost"], 0.0)

    def test_loader_dedupes_and_filters(self):
        """Management command keeps min price per OPIS id and drops non-US."""
        from io import StringIO

        from django.core.management import call_command
        # Reuse the bundled CSV path via settings default.
        out = StringIO()
        call_command("load_fuel_prices", "--flush", stdout=out)
        # Every loaded station must be a US state and have a positive price.
        self.assertTrue(FuelStation.objects.exists())
        self.assertFalse(
            FuelStation.objects.filter(state__in=["ON", "AB", "BC"]).exists())
        self.assertEqual(
            FuelStation.objects.filter(retail_price__lte=0).count(), 0)

    def test_loader_places_station_at_exit_not_centroid(self):
        """A station whose address exit is in the index lands on the exit."""
        import csv as _csv
        import tempfile

        from django.core.management import call_command
        from django.test import override_settings

        # Exit index with one known interchange, far from the city centroid.
        exit_lat, exit_lon = 37.0842, -94.5133  # Joplin, MO area on I-44
        exit_csv = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="")
        w = _csv.writer(exit_csv)
        w.writerow(["highway", "exit", "lat", "lon"])
        w.writerow(["I44", "4", exit_lat, exit_lon])
        exit_csv.close()

        fuel_csv = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="")
        w = _csv.writer(fuel_csv)
        w.writerow(["OPIS Truckstop ID", "Truckstop Name", "Address",
                    "City", "State", "Rack ID", "Retail Price"])
        w.writerow(["1", "TEST STOP", "I-44, EXIT 4 & US-71",
                    "Joplin", "MO", "1", "3.10"])
        fuel_csv.close()

        with override_settings(US_EXITS_CSV_PATH=exit_csv.name):
            call_command("load_fuel_prices", "--flush", "--csv", fuel_csv.name)

        s = FuelStation.objects.get(opis_id="1")
        self.assertEqual(s.geocode_source, FuelStation.EXIT)
        self.assertAlmostEqual(s.location.y, exit_lat, places=3)
        self.assertAlmostEqual(s.location.x, exit_lon, places=3)

    def test_loader_snaps_to_highway_when_no_exit(self):
        """A US-route station with no exit snaps to the highway point index."""
        import csv as _csv
        import tempfile

        from django.core.management import call_command
        from django.test import override_settings

        pt_lat, pt_lon = 31.51, -82.86  # a point on US-441 next to Douglas, GA
        pts = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="")
        w = _csv.writer(pts)
        w.writerow(["ref", "lat", "lon"])
        w.writerow(["US441", pt_lat, pt_lon])
        pts.close()

        fuel = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="")
        w = _csv.writer(fuel)
        w.writerow(["OPIS Truckstop ID", "Truckstop Name", "Address",
                    "City", "State", "Rack ID", "Retail Price"])
        # Douglas, GA is on US-441; the address has no EXIT.
        w.writerow(["9", "US ROUTE STOP", "US-441 & GA-135",
                    "Douglas", "GA", "1", "3.20"])
        fuel.close()

        with override_settings(US_HIGHWAY_POINTS_CSV_PATH=pts.name,
                               US_EXITS_CSV_PATH="/nonexistent.csv"):
            call_command("load_fuel_prices", "--flush", "--csv", fuel.name)

        s = FuelStation.objects.get(opis_id="9")
        self.assertEqual(s.geocode_source, FuelStation.HIGHWAY)
        self.assertAlmostEqual(s.location.y, pt_lat, places=3)


# ---------------------------------------------------------------------------
# Routing service (ORS) -- mocked, no DB.
# ---------------------------------------------------------------------------
class RoutingTests(SimpleTestCase):

    @patch("route.services.routing.requests.get")
    def test_geocode_success(self, mock_get):
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "features": [{"geometry": {"coordinates": [-74.0060, 40.7128]}}]}
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        coords, err = routing._geocode("New York, NY", "test_key")
        self.assertIsNone(err)
        self.assertEqual(coords, [-74.0060, 40.7128])

    @patch("route.services.routing.requests.get")
    def test_geocode_not_found(self, mock_get):
        mock_response = MagicMock()
        mock_response.json.return_value = {"features": []}
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        coords, err = routing._geocode("UnknownPlace123", "test_key")
        self.assertIsNone(coords)
        self.assertEqual(err, "No results found.")

    @patch("route.services.routing.requests.post")
    def test_directions_success(self, mock_post):
        mock_response = MagicMock()
        mock_response.json.return_value = {"features": [{
            "properties": {"summary": {"distance": 160934.4}},  # 100 miles
            "geometry": {"coordinates": [[-74.0, 40.0], [-75.0, 40.0]]}}]}
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        route_data, err = routing._directions([-74.0, 40.0], [-75.0, 40.0], "test_key")
        self.assertIsNone(err)
        self.assertEqual(route_data["distance_miles"], 100.0)
        self.assertEqual(route_data["start_coords"], [-74.0, 40.0])
        self.assertEqual(route_data["end_coords"], [-75.0, 40.0])

    @patch("route.services.routing._directions")
    @patch("route.services.routing._geocode")
    def test_local_geocode_avoids_ors_geocode_calls(self, mock_geocode, mock_directions):
        """
        "City, ST" endpoints resolve offline, so a fresh request makes ONE ORS
        call (directions) and zero geocode calls -- the assignment's ideal.
        """
        cache.clear()
        mock_directions.return_value = (
            {"distance_miles": 960.0, "geometry": [[-87.6, 41.9], [-96.8, 32.8]],
             "start_coords": [-87.6, 41.9], "end_coords": [-96.8, 32.8]}, None)
        with self.settings(ORS_API_KEY="fake-key"):
            route, err = routing.get_route("Chicago, IL", "Dallas, TX")

        self.assertIsNone(err)
        self.assertIsNotNone(route)
        mock_geocode.assert_not_called()          # both resolved locally
        self.assertEqual(mock_directions.call_count, 1)

    @patch("route.services.routing._directions")
    def test_get_route_caches_results(self, mock_directions):
        """Repeat (start, end) serves from cache -> zero ORS calls."""
        cache.clear()
        mock_directions.return_value = (
            {"distance_miles": 960.0, "geometry": [[-87.6, 41.9], [-96.8, 32.8]],
             "start_coords": [-87.6, 41.9], "end_coords": [-96.8, 32.8]}, None)
        with self.settings(ORS_API_KEY="fake-key"):
            route1, _ = routing.get_route("Chicago, IL", "Dallas, TX")
            route2, _ = routing.get_route("chicago, il", "  Dallas, TX  ")

        self.assertEqual(route1, route2)
        self.assertEqual(mock_directions.call_count, 1)   # second was cached


class LocalGeocoderTests(SimpleTestCase):

    def test_resolves_city_state_abbrev(self):
        from route.services import local_geocoder
        coords = local_geocoder.geocode("Chicago, IL")
        self.assertIsNotNone(coords)
        lon, lat = coords
        self.assertAlmostEqual(lat, 41.8, delta=0.5)
        self.assertAlmostEqual(lon, -87.6, delta=0.5)

    def test_resolves_full_state_name(self):
        from route.services import local_geocoder
        self.assertIsNotNone(local_geocoder.geocode("Dallas, Texas"))

    def test_returns_none_without_state(self):
        from route.services import local_geocoder
        self.assertIsNone(local_geocoder.geocode("Chicago"))

    def test_returns_none_for_unknown_city(self):
        from route.services import local_geocoder
        self.assertIsNone(local_geocoder.geocode("Nowheresville, ZZ"))


# ---------------------------------------------------------------------------
# API endpoint -- DB-backed, ORS mocked.
# ---------------------------------------------------------------------------
class RouteViewTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        FuelStation.objects.bulk_create([
            _station("v78", -78.0, 40.0, 3.10, name="V78"),
            _station("v80", -80.0, 40.0, 2.90, name="V80"),
            _station("v82", -82.0, 40.0, 3.00, name="V82"),
            _station("v84", -84.0, 40.0, 2.95, name="V84"),
        ])

    def setUp(self):
        self.client = Client()
        cache.clear()

    def test_get_missing_fields(self):
        response = self.client.get("/api/route/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("start", response.json())
        self.assertIn("end", response.json())

    @patch("route.services.routing.get_route")
    def test_get_geocoding_error(self, mock_get_route):
        mock_get_route.return_value = (
            None, "Could not geocode start location 'InvalidCity': No results found.")
        response = self.client.get(
            "/api/route/", data={"start": "InvalidCity", "end": "Los Angeles, CA"})
        self.assertEqual(response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn("error", response.json())

    @patch("route.services.routing.get_route")
    def test_geometry_simplified_by_default(self, mock_get_route):
        big_geometry = [[float(i) * 0.001, 40.0] for i in range(5000)]
        mock_get_route.return_value = (
            {"distance_miles": 800.0, "geometry": big_geometry,
             "start_coords": big_geometry[0], "end_coords": big_geometry[-1]}, None)
        response = self.client.get("/api/route/", data={"start": "A", "end": "B"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        route = response.json()["route"]
        self.assertLessEqual(len(route), 300)
        self.assertEqual(route[0], big_geometry[0])
        self.assertEqual(route[-1], big_geometry[-1])

    @patch("route.services.routing.get_route")
    def test_geometry_none_omits_route(self, mock_get_route):
        mock_get_route.return_value = (
            {"distance_miles": 100.0, "geometry": [[-74.0, 40.0], [-75.0, 40.0]],
             "start_coords": [-74.0, 40.0], "end_coords": [-75.0, 40.0]}, None)
        response = self.client.get(
            "/api/route/", data={"start": "A", "end": "B", "geometry": "none"})
        self.assertEqual(response.json()["route"], [])

    @patch("route.services.routing.get_route")
    def test_get_successful_route(self, mock_get_route):
        mock_get_route.return_value = (
            {"distance_miles": 800.0,
             "geometry": [[-74.0, 40.0], [-80.0, 40.0], [-85.0, 40.0]],
             "start_coords": [-74.0, 40.0], "end_coords": [-85.0, 40.0]}, None)
        response = self.client.get(
            "/api/route/", data={"start": "New York, NY", "end": "Chicago, IL"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["distance"], 800.0)
        for key in ("fuel_stops", "total_cost", "map_url", "route", "map"):
            self.assertIn(key, data)
        self.assertGreater(data["total_cost"], 0)
        self.assertTrue(data["map_url"].startswith("https://www.google.com/maps/dir/"))

    @patch("route.services.routing.get_route")
    def test_response_includes_geojson_map(self, mock_get_route):
        """The GeoJSON `map` has a route LineString plus a Point per stop."""
        mock_get_route.return_value = (
            {"distance_miles": 800.0,
             "geometry": [[-74.0, 40.0], [-80.0, 40.0], [-85.0, 40.0]],
             "start_coords": [-74.0, 40.0], "end_coords": [-85.0, 40.0]}, None)
        response = self.client.get(
            "/api/route/", data={"start": "New York, NY", "end": "Chicago, IL"})
        fc = response.json()["map"]
        self.assertEqual(fc["type"], "FeatureCollection")
        kinds = [f["geometry"]["type"] for f in fc["features"]]
        self.assertIn("LineString", kinds)
        self.assertIn("Point", kinds)
        # every stop is a Point feature carrying its price + provenance
        stops = [f for f in fc["features"] if f["properties"]["kind"] == "fuel_stop"]
        self.assertEqual(len(stops), len(response.json()["fuel_stops"]))
        self.assertIn("geocode_source", stops[0]["properties"])

    @patch("route.services.routing.get_route")
    def test_geojson_map_has_no_linestring_when_geometry_none(self, mock_get_route):
        mock_get_route.return_value = (
            {"distance_miles": 800.0,
             "geometry": [[-74.0, 40.0], [-80.0, 40.0], [-85.0, 40.0]],
             "start_coords": [-74.0, 40.0], "end_coords": [-85.0, 40.0]}, None)
        response = self.client.get(
            "/api/route/",
            data={"start": "New York, NY", "end": "Chicago, IL", "geometry": "none"})
        kinds = [f["geometry"]["type"] for f in response.json()["map"]["features"]]
        self.assertNotIn("LineString", kinds)
