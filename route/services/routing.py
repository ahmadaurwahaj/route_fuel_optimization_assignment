"""
OpenRouteService routing.

"City, ST" endpoints are geocoded offline, so the common case is a single ORS
call (directions); non-city inputs cost one geocode call each. Results are
cached, so repeats cost nothing. route_data is
{distance_miles, geometry [[lon,lat],...], start_coords, end_coords}.
"""

import hashlib
import logging

import requests
from django.conf import settings
from django.core.cache import cache

from route.services import local_geocoder

logger = logging.getLogger(__name__)

ORS_BASE = "https://api.openrouteservice.org"
METERS_PER_MILE = 1609.344


def get_route(start: str, end: str) -> tuple[dict | None, str | None]:
    """
    Resolves the start and end locations, then fetches the driving route.

    Endpoints are geocoded offline when they are "City, ST"; otherwise they
    fall back to an ORS geocode call.  Returns (route_data, None) on success or
    (None, error_message) on failure.  Successful lookups are cached for
    ``ROUTE_CACHE_TTL`` seconds so repeat requests hit ORS zero times.
    """
    api_key = settings.ORS_API_KEY
    if not api_key:
        return None, "ORS_API_KEY is not configured."

    cache_key = _cache_key(start, end)
    cached = cache.get(cache_key)
    if cached is not None:
        logger.info("route cache HIT for %r -> %r", start, end)
        return cached, None

    start_coords, err = _resolve(start, api_key)
    if err or start_coords is None:
        return None, f"Could not geocode start location '{start}': {err or 'No coordinates found'}"

    end_coords, err = _resolve(end, api_key)
    if err or end_coords is None:
        return None, f"Could not geocode end location '{end}': {err or 'No coordinates found'}"

    route_data, err = _directions(start_coords, end_coords, api_key)
    if route_data is not None:
        # Keep the caller's original query strings so downstream code can
        # build a Google Maps link with human-readable endpoint labels
        # instead of raw coords (Maps snaps coords to arbitrary POIs).
        route_data["start_query"] = start
        route_data["end_query"] = end
        cache.set(cache_key, route_data, timeout=settings.ROUTE_CACHE_TTL)
    return route_data, err


def _resolve(location: str, api_key: str) -> tuple[list[float] | None, str | None]:
    """Local geocode first (no API call); fall back to ORS geocoding."""
    local = local_geocoder.geocode(location)
    if local is not None:
        logger.info("local geocode HIT for %r", location)
        return local, None
    return _geocode(location, api_key)


def _cache_key(start: str, end: str) -> str:
    normalized = f"{start.strip().lower()}|{end.strip().lower()}"
    digest = hashlib.md5(normalized.encode("utf-8")).hexdigest()
    return f"route:{digest}"


def _geocode(location: str, api_key: str) -> tuple[list[float] | None, str | None]:
    """Resolve a location to [lon, lat] via ORS geocode, restricted to the US."""
    try:
        response = requests.get(
            f"{ORS_BASE}/geocode/search",
            params={
                "api_key": api_key,
                "text": location,
                "boundary.country": "US",
                "size": 1,
            },
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        features = data.get("features", [])
        if not features:
            return None, "No results found."
        coords: list[float] = features[0]["geometry"]["coordinates"]  # [lon, lat]
        return coords, None
    except requests.RequestException as exc:
        logger.error("ORS geocode error for '%s': %s", location, exc)
        return None, str(exc)


def _directions(
    start_coords: list[float],
    end_coords: list[float],
    api_key: str,
) -> tuple[dict | None, str | None]:
    """Call ORS directions; return geometry, distance, and the endpoints."""
    try:
        response = requests.post(
            f"{ORS_BASE}/v2/directions/driving-car/geojson",
            json={"coordinates": [start_coords, end_coords]},
            headers={
                "Authorization": api_key,
                "Content-Type": "application/json",
            },
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()

        feature = data["features"][0]
        properties = feature["properties"]
        geometry_coords: list[list[float]] = feature["geometry"]["coordinates"]

        distance_meters: float = properties["summary"]["distance"]
        distance_miles = distance_meters / METERS_PER_MILE

        return {
            "distance_miles": round(distance_miles, 2),
            "geometry": geometry_coords,
            "start_coords": start_coords,
            "end_coords": end_coords,
        }, None

    except requests.RequestException as exc:
        logger.error("ORS directions error: %s", exc)
        return None, f"Routing API error: {exc}"
    except (KeyError, IndexError) as exc:
        logger.error("Unexpected ORS response structure: %s", exc)
        return None, "Unexpected response from routing API."
