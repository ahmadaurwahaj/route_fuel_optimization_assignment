"""
One-time script to build route/data/us_cities.csv from the GeoNames US dump.

Run: python scripts/build_cities.py

GeoNames US.txt columns (tab-separated):
  0: geonameid, 1: name, 2: asciiname, 3: alternatenames, 4: latitude,
  5: longitude, 6: feature class, 7: feature code, 8: country code,
  9: cc2, 10: admin1 code (state abbr), 11: admin2 code, 12: admin3 code,
  13: admin4 code, 14: population, 15: elevation, 16: dem,
  17: timezone, 18: modification date

We keep only feature class 'P' (populated places) and output:
  city, state_id, lat, lng
"""

import csv
import zipfile

GEONAMES_ZIP = "/tmp/geonames_us.zip"
OUTPUT = "route/data/us_cities.csv"


def main():
    print("Extracting GeoNames US data...")
    with zipfile.ZipFile(GEONAMES_ZIP) as z:
        with z.open("US.txt") as f:
            lines = f.read().decode("utf-8").splitlines()

    print(f"Total records: {len(lines)}")

    seen: dict[tuple[str, str], tuple[str, str]] = {}  # (city_lower, state) -> (lat, lng)

    for line in lines:
        parts = line.split("\t")
        if len(parts) < 19:
            continue
        feature_class = parts[6]
        if feature_class != "P":
            continue

        name = parts[2].strip()   # asciiname
        lat = parts[4].strip()
        lng = parts[5].strip()
        state = parts[10].strip().upper()  # admin1 code = state abbreviation

        if not name or not lat or not lng or not state:
            continue
        if len(state) != 2:
            continue

        key = (name.lower(), state)
        # Prefer higher-population entry (keep first encountered — GeoNames is sorted by pop desc)
        if key not in seen:
            seen[key] = (lat, lng)

    print(f"Unique city/state pairs: {len(seen)}")

    with open(OUTPUT, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["city", "state_id", "lat", "lng"])
        for (city, state), (lat, lng) in seen.items():
            writer.writerow([city, state, lat, lng])

    print(f"Written to {OUTPUT}")


if __name__ == "__main__":
    main()
