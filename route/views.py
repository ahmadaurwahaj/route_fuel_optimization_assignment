from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from route.serializers import RouteRequestSerializer
from route.services import optimizer, routing

# ~300 points is visually indistinguishable from a 3-5k-point ORS polyline.
SIMPLIFIED_GEOMETRY_MAX_POINTS = 300


class RouteView(APIView):
    """
    GET /api/route/?start=...&end=...[&geometry=simplified|full|none]

    Accepts start and end location names within the United States as query
    parameters and returns an optimized trip plan: fuel stops, total cost, a
    map link, the route geometry, and a ready-to-render GeoJSON ``map``.

    ``geometry`` (optional, default ``simplified``):
      - ``simplified`` -- downsampled to ~300 points; keeps first and last.
      - ``full``       -- raw ORS polyline (large but street-accurate).
      - ``none``       -- omit the polyline; ``route`` is [] and the GeoJSON
                          carries only the fuel-stop points.
    """

    def get(self, request):
        serializer = RouteRequestSerializer(data=request.query_params)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        start: str = serializer.validated_data["start"]
        end: str = serializer.validated_data["end"]

        route_data, error = routing.get_route(start, end)
        if error or route_data is None:
            return Response(
                {"error": error or "Could not retrieve route data."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        result = optimizer.build_trip_plan(route_data)

        geometry_mode = request.query_params.get("geometry", "simplified").lower()
        if geometry_mode == "none":
            result["route"] = []
        elif geometry_mode != "full":
            result["route"] = _simplify_geometry(
                result["route"], SIMPLIFIED_GEOMETRY_MAX_POINTS,
            )

        result["map"] = _build_geojson(
            result["route"], result["fuel_stops"], result["distance"],
        )

        return Response(result, status=status.HTTP_200_OK)


def _simplify_geometry(coords: list[list[float]], max_points: int) -> list[list[float]]:
    """Stride-based downsample keeping the first and last point."""
    if len(coords) <= max_points:
        return coords
    step = (len(coords) - 1) / (max_points - 1)
    return [coords[round(i * step)] for i in range(max_points)]


def _build_geojson(route: list[list[float]], fuel_stops: list[dict],
                   distance: float) -> dict:
    """FeatureCollection: a route LineString (if any) plus a Point per stop."""
    features: list[dict] = []
    if route:
        features.append({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": route},
            "properties": {"kind": "route", "distance_miles": distance},
        })
    for stop in fuel_stops:
        features.append({
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [stop["longitude"], stop["latitude"]],
            },
            "properties": {
                "kind": "fuel_stop",
                "name": stop["name"],
                "city": stop["city"],
                "state": stop["state"],
                "price_per_gallon": stop["price_per_gallon"],
                "distance_from_start": stop["distance_from_start"],
                "detour_miles": stop["detour_miles"],
                "geocode_source": stop["geocode_source"],
            },
        })
    return {"type": "FeatureCollection", "features": features}
