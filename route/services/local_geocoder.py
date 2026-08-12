"""
Offline "City, ST" -> [lon, lat] from the bundled cities file, so the common
case skips ORS geocoding. Returns None for anything it can't resolve (bare
city, street address, typo) so the caller can fall back to ORS.
"""

from functools import lru_cache

from django.conf import settings

from route.services.geocoding import load_city_coords

_STATE_NAME_TO_ABBR = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX",
    "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC",
}


@lru_cache(maxsize=1)
def _coords():
    return load_city_coords(settings.US_CITIES_CSV_PATH)


def geocode(location: str) -> list[float] | None:
    """Resolve "City, ST" or "City, State Name" to [lon, lat] (ORS order), or None."""
    if not location or "," not in location:
        return None
    city_part, _, region = location.rpartition(",")
    city = city_part.strip().lower()
    region = region.strip()
    if not city or not region:
        return None

    if len(region) == 2:
        state = region.upper()
    else:
        state = _STATE_NAME_TO_ABBR.get(region.lower())
    if not state:
        return None

    hit = _coords().get((city, state))
    if hit is None:
        return None
    lat, lon = hit
    return [lon, lat]
