"""
Load the OPIS fuel-price CSV into PostgreSQL.

Idempotent (upsert on OPIS Truckstop ID). Non-US, un-geocodable, and bad-price
rows are skipped and counted so the load is auditable, not silently lossy.
"""

import csv
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.management.base import BaseCommand
from django.db import transaction

from route.models import FuelStation
from route.services.address_parser import parse_address
from route.services.geocoding import (
    ExitIndex,
    HighwayPointIndex,
    StatePolygonIndex,
    canon_highway,
    haversine_miles,
    load_city_coords,
)

# 50 states + DC; Canadian provinces (AB, BC, ON, ...) are dropped.
US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS "
    "MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV "
    "WI WY DC".split()
)


class Command(BaseCommand):
    help = "Load/refresh fuel stations from the OPIS CSV into PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument(
            "--csv",
            default=str(settings.FUEL_CSV_PATH),
            help="Path to the OPIS fuel-price CSV.",
        )
        parser.add_argument(
            "--flush",
            action="store_true",
            help="Delete all existing stations before loading.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=1000,
            help="Rows per bulk upsert batch.",
        )

    def handle(self, *args, **opts):
        city_coords = load_city_coords(settings.US_CITIES_CSV_PATH)
        exit_index = ExitIndex.load(settings.US_EXITS_CSV_PATH)
        highway_index = HighwayPointIndex.load(settings.US_HIGHWAY_POINTS_CSV_PATH)
        state_polys = StatePolygonIndex.from_cities(settings.US_CITIES_CSV_PATH)

        best: dict[str, FuelStation] = {}  # opis_id -> cheapest seen
        skipped = {"non_us": 0, "no_city": 0, "no_geocode": 0, "bad_price": 0}
        sources = {FuelStation.EXIT: 0, FuelStation.HIGHWAY: 0, FuelStation.CENTROID: 0}
        # OPIS rows whose address exit resolved outside the labeled state.
        # Recovered = fallback tier still placed the station in-state.
        # Critical = fallback also failed; the row is dropped from the DB.
        # Keyed by OPIS id so multi-price rows for one station don't double-count.
        anomalies_recovered: dict[str, str] = {}
        anomalies_critical: dict[str, str] = {}

        with open(opts["csv"], newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                opis_id = row.get("OPIS Truckstop ID", "").strip()
                city = row.get("City", "").strip()
                state = row.get("State", "").strip().upper()
                address = row.get("Address", "").strip()

                if not opis_id or not city:
                    skipped["no_city"] += 1
                    continue
                if state not in US_STATES:
                    skipped["non_us"] += 1
                    continue
                try:
                    price = Decimal(row.get("Retail Price", "0"))
                except (InvalidOperation, TypeError):
                    skipped["bad_price"] += 1
                    continue
                if price <= 0:
                    skipped["bad_price"] += 1
                    continue

                point, source, anomaly = self._geocode(
                    address, city, state,
                    city_coords, exit_index, highway_index, state_polys)
                if anomaly is not None:
                    msg = f"  OPIS {opis_id} ({city}, {state}): {anomaly}"
                    recovered = (point is not None
                                 and state_polys.contains(state, point.y, point.x))
                    bucket = anomalies_recovered if recovered else anomalies_critical
                    bucket.setdefault(opis_id, msg)
                if point is None:
                    skipped["no_geocode"] += 1
                    continue

                existing = best.get(opis_id)
                if existing is not None and existing.retail_price <= price:
                    continue

                best[opis_id] = FuelStation(
                    opis_id=opis_id,
                    name=row.get("Truckstop Name", "").strip(),
                    address=address,
                    city=city,
                    state=state,
                    retail_price=price.quantize(Decimal("0.0001")),
                    location=point,
                    geocode_source=source,
                )

        for s in best.values():
            sources[s.geocode_source] += 1
        stations = list(best.values())

        with transaction.atomic():
            if opts["flush"]:
                deleted, _ = FuelStation.objects.all().delete()
                self.stdout.write(f"Flushed {deleted} existing station(s).")

            FuelStation.objects.bulk_create(
                stations,
                batch_size=opts["batch_size"],
                update_conflicts=True,
                unique_fields=["opis_id"],
                update_fields=["name", "address", "city", "state",
                               "retail_price", "location", "geocode_source"],
            )

        total = len(stations) or 1
        located = sources[FuelStation.EXIT] + sources[FuelStation.HIGHWAY]
        self.stdout.write(self.style.SUCCESS(
            f"Loaded {len(stations)} stations -- "
            f"{located} on a real highway [{100 * located // total}%] "
            f"({sources[FuelStation.EXIT]} exit, "
            f"{sources[FuelStation.HIGHWAY]} highway-snap), "
            f"{sources[FuelStation.CENTROID]} city-centroid. "
            f"Skipped: {skipped['non_us']} non-US, "
            f"{skipped['no_geocode']} un-geocodable, "
            f"{skipped['bad_price']} bad price."
        ))
        if anomalies_recovered:
            self.stdout.write(self.style.WARNING(
                f"\n{len(anomalies_recovered)} station(s) with address/city "
                f"contradictions (exit resolved outside labeled state) "
                f"recovered via highway-snap or centroid fallback. First 5:"
            ))
            for line in list(anomalies_recovered.values())[:5]:
                self.stdout.write(line)
        if anomalies_critical:
            self.stdout.write(self.style.ERROR(
                f"\n{len(anomalies_critical)} station(s) with address/city "
                f"contradictions where the fallback tier could not place "
                f"the station in the labeled state -- these rows are "
                f"dropped from the DB. Review needed:"
            ))
            for line in list(anomalies_critical.values())[:10]:
                self.stdout.write(line)

    @staticmethod
    def _geocode(address, city, state, city_coords, exit_index, highway_index,
                 state_polys):
        """
        Resolve a station to (point, source, anomaly).

        Tries the exit index first (filtered to the labeled state), then
        snaps to the named highway near the city, then falls back to the
        city centroid. ``anomaly`` is a human-readable string when the
        address's exit resolved outside the labeled state -- the placement
        is downgraded and the caller logs the row for data-quality review.
        """
        parsed = parse_address(address)
        centroid = city_coords.get((city.lower(), state))
        anomaly: str | None = None

        if parsed.exit:
            all_hits: list[tuple[float, float]] = []
            for highway in parsed.highways:
                all_hits.extend(exit_index.lookup(highway, parsed.exit))
            if all_hits:
                in_state = [c for c in all_hits
                            if state_polys.contains(state, c[0], c[1])]
                if in_state:
                    # Tie-break (same exit number on separate spurs of the
                    # same highway within one state): closest to the city.
                    if len(in_state) > 1 and centroid is not None:
                        lat, lon = min(in_state, key=lambda c: haversine_miles(
                            c[0], c[1], centroid[0], centroid[1]))
                    else:
                        lat, lon = in_state[0]
                    return Point(lon, lat, srid=4326), FuelStation.EXIT, None
                # OPIS address names an exit that doesn't reach the labeled
                # state (contradictory row); downgrade to highway-snap.
                anomaly = (
                    f"address {address!r} resolved to {len(all_hits)} "
                    f"exit(s), none inside {state} -- downgraded"
                )

        # Highway-snap and centroid both need the centroid to anchor "near".
        if centroid is not None:
            clat, clon = centroid
            hit = exit_index.nearest(parsed.highways, clat, clon)
            if hit is None:
                refs = [canon_highway(h, state) for h in parsed.highways]
                hit = highway_index.nearest(refs, clat, clon)
            if hit is not None:
                lat, lon = hit
                return Point(lon, lat, srid=4326), FuelStation.HIGHWAY, anomaly
            return Point(clon, clat, srid=4326), FuelStation.CENTROID, anomaly

        return None, None, anomaly
