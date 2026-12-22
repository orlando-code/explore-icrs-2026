#!/usr/bin/env python3
"""Find emissions.dev flight routes whose origin text resolved to the wrong place.

emissions.dev geocodes ``origin_location`` as free text, so an organisation name can land
in another city or country (e.g. "World Wildlife Fund - Indonesia" -> Kathmandu). For each
flight route in the latest travel legs this compares the API's resolved origin with our
own geocode of the people on that route. Routes more than ``--max-offset-km`` away are
re-queried with place names reverse-geocoded (Google) from our coordinates, most specific
first (or the capital, for delegates whose institute is abroad); the first that resolves
within the threshold ("fixed"), or the best one if it at least halves the error and is
within 250 km ("improved"), is written to ``data/overrides/emissions_origin_locations.csv``,
which ``load_attendee_legs`` applies. Rows with status "manual" are hand-entered and kept.

Run after a pipeline build (needs pipeline/artifacts/emissions_travel_legs.csv), then
rebuild emissions:  python scripts/pipeline/build_pipeline.py --from emissions
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd
import requests

from src.data_paths import EMISSIONS_ORIGIN_LOCATIONS_CSV, EMISSIONS_ORIGIN_REVERSE_CACHE_JSON
from src.emissions.travel_emissions import (
    DEFAULT_TRAVEL_CACHE_PATH,
    MISSING_ROUTES_KEY_NAME,
    _cache_key,
    _central_params_for_route,
    _query_travel_emissions,
    load_api_key,
)
from src.geocoding.capital_coords import resolve_capital_fallback
from src.sources.delegates import country_to_iso2
from src.geocoding.google_geocode import load_google_maps_api_key
from src.util.geo_math import haversine_km
from src.util.json_io import load_json, save_json

GOOGLE_REVERSE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
# Most specific first: town, then district/county, then state/province.
REVERSE_RESULT_TYPES = ("locality", "administrative_area_level_2", "administrative_area_level_1")
APPLIED_STATUSES = {"fixed", "improved", "manual"}
IMPROVED_MAX_KM = 250.0
FIELDS = [
    "origin_country",
    "origin_location",
    "query_location",
    "people",
    "our_lat",
    "our_lon",
    "old_resolved",
    "old_offset_km",
    "new_resolved",
    "new_offset_km",
    "status",
]


def _country_name(code: str) -> str:
    import pycountry

    match = pycountry.countries.get(alpha_2=str(code or "").upper())
    return match.name if match else ""


def _resolved_origin(payload: dict) -> tuple[float, float, str] | None:
    origin = (((payload or {}).get("data") or {}).get("attributes") or {}).get("route", {}).get("origin") or {}
    if origin.get("lat") is None or origin.get("lon") is None:
        return None
    return float(origin["lat"]), float(origin["lon"]), str(origin.get("resolved") or "")


def _reverse_place_names(lat: float, lon: float, *, api_key: str, cache: dict) -> list[str]:
    key = f"{lat:.4f},{lon:.4f}"
    if key not in cache:
        names: list[str] = []
        for result_type in REVERSE_RESULT_TYPES:
            response = requests.get(
                GOOGLE_REVERSE_URL,
                params={"latlng": key, "result_type": result_type, "key": api_key},
                timeout=20,
            )
            response.raise_for_status()
            results = response.json().get("results") or []
            if results:
                names.append(str(results[0].get("formatted_address") or "").strip())
            time.sleep(0.05)
        cache[key] = [name for name in names if name]
        save_json(EMISSIONS_ORIGIN_REVERSE_CACHE_JSON, cache)
    return list(cache[key])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--legs", type=Path, default=PROJECT_ROOT / "pipeline/artifacts/emissions_travel_legs.csv")
    parser.add_argument("--max-offset-km", type=float, default=100.0)
    parser.add_argument("--dry-run", action="store_true", help="Report offsets from the cache only; no API calls.")
    args = parser.parse_args()

    legs = pd.read_csv(args.legs, dtype={"origin_country": str, "origin_location": str})
    legs = legs[legs["transport_mode"].eq("flight")].dropna(subset=["latitude", "longitude"])
    cache = load_json(DEFAULT_TRAVEL_CACHE_PATH, default={})
    reverse_cache = load_json(EMISSIONS_ORIGIN_REVERSE_CACHE_JSON, default={})
    emissions_key = google_key = None
    if not args.dry_run:
        emissions_key = load_api_key(key_name=MISSING_ROUTES_KEY_NAME)
        google_key = load_google_maps_api_key()

    existing: dict[tuple[str, str], dict] = {}
    if EMISSIONS_ORIGIN_LOCATIONS_CSV.exists():
        with EMISSIONS_ORIGIN_LOCATIONS_CSV.open(encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                existing[(row["origin_country"], row["origin_location"])] = row

    def lookup(country: str, location: str) -> tuple[float, float, str] | None:
        params = _central_params_for_route(country, location, "flight")
        payload = cache.get(_cache_key(params))
        if payload is None and emissions_key:
            try:
                payload = _query_travel_emissions(
                    params, api_key=emissions_key, cache=cache,
                    cache_path=DEFAULT_TRAVEL_CACHE_PATH, pause_seconds=0.2,
                )
            except requests.HTTPError as exc:
                print(f"  ! {country} · {location}: {exc}")
                return None
        return _resolved_origin(payload) if payload else None

    # Applied rows are kept even when their route no longer appears under its old label
    # (the legs file already carries the replacement), and replacement labels are not
    # re-checked as routes of their own.
    out_rows: list[dict] = [row for row in existing.values() if row.get("status") in APPLIED_STATUSES]
    replacements = {(row["origin_country"], row["query_location"]) for row in out_rows}
    checked = flagged = fixed = 0
    for (country, location), group in legs.groupby(["origin_country", "origin_location"], sort=True):
        our_lat = float(group["latitude"].median())
        our_lon = float(group["longitude"].median())
        previous = existing.get((country, location))
        if (previous and previous.get("status") in APPLIED_STATUSES) or (country, location) in replacements:
            continue
        # Foreign delegates (institute abroad, e.g. a WCS New York affiliation for a
        # delegate from Fiji) fly from their own country: target its capital instead.
        country_name = _country_name(country)
        target_lat, target_lon, capital = our_lat, our_lon, ""
        checked += 1
        old = lookup(country, location)
        old_offset = haversine_km(our_lat, our_lon, old[0], old[1]) if old else None
        if old_offset is not None and old_offset <= args.max_offset_km:
            continue
        if country_name:
            if args.dry_run:
                names = reverse_cache.get(f"{our_lat:.4f},{our_lon:.4f}") or []
            else:
                names = _reverse_place_names(our_lat, our_lon, api_key=google_key, cache=reverse_cache)
            where = country_to_iso2(names[-1].rsplit(",", 1)[-1].strip()) if names else ""
            if where and where != country:
                fallback = resolve_capital_fallback("", country_name)
                if fallback:
                    capital, target_lat, target_lon, _ = fallback
        old = lookup(country, location)
        old_offset = haversine_km(target_lat, target_lon, old[0], old[1]) if old else None
        if old_offset is not None and old_offset <= args.max_offset_km:
            continue
        flagged += 1
        row = {
            "origin_country": country, "origin_location": location, "query_location": "",
            "people": int(group["presenter"].nunique()), "our_lat": round(target_lat, 4), "our_lon": round(target_lon, 4),
            "old_resolved": old[2] if old else "", "old_offset_km": round(old_offset) if old_offset is not None else "",
            "new_resolved": "", "new_offset_km": "", "status": "unresolved",
        }
        if args.dry_run:
            row["status"] = "dry_run"
            out_rows.append(row)
            continue
        if capital:
            names = [capital, f"{capital}, {country_name}"]
        else:
            names = _reverse_place_names(our_lat, our_lon, api_key=google_key, cache=reverse_cache)
        candidates: list[str] = []
        for name in names:
            # emissions.dev already gets origin_country; a trailing "USA" sends some
            # queries to a centroid in Missouri, so also try the name without it.
            for option in (name, name.rsplit(",", 1)[0].strip() if "," in name else ""):
                if option and option not in candidates and option != location:
                    candidates.append(option)
        best: tuple[float, str, str] | None = None
        for candidate in candidates:
            new = lookup(country, candidate)
            if not new:
                continue
            offset = haversine_km(target_lat, target_lon, new[0], new[1])
            if best is None or offset < best[0]:
                best = (offset, candidate, new[2])
            if offset <= args.max_offset_km:
                break
        if best is not None:
            offset, candidate, resolved = best
            if offset <= args.max_offset_km:
                status = "fixed"
            elif offset <= IMPROVED_MAX_KM and (old_offset is None or offset * 2 <= old_offset):
                status = "improved"  # e.g. island sites: nearest resolvable place
            else:
                status = "unresolved"
            if status != "unresolved":
                row.update(query_location=candidate, new_resolved=resolved, new_offset_km=round(offset), status=status)
                fixed += 1
        out_rows.append(row)
        print(f"  {row['status']:10} {country} · {location[:40]:40} {row['old_offset_km']} km -> {row['query_location']}")

    print(f"checked {checked} routes, {flagged} more than {args.max_offset_km:.0f} km off, {fixed} fixed")
    if args.dry_run:
        flagged_rows = [row for row in out_rows if row.get("status") == "dry_run"]
        for row in sorted(flagged_rows, key=lambda r: -float(r["old_offset_km"] or 0))[:40]:
            print(f"  {row['origin_country']} · {row['origin_location'][:45]:45} {row['people']:>3}p  {row['old_offset_km']} km  {row['old_resolved'][:60]}")
        return
    EMISSIONS_ORIGIN_LOCATIONS_CSV.parent.mkdir(parents=True, exist_ok=True)
    with EMISSIONS_ORIGIN_LOCATIONS_CSV.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in sorted(out_rows, key=lambda r: (r["origin_country"], r["origin_location"])):
            writer.writerow({field: row.get(field, "") for field in FIELDS})
    print(f"wrote {EMISSIONS_ORIGIN_LOCATIONS_CSV.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
