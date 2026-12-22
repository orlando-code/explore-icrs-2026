"""Estimate conference travel emissions via emissions.dev."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import pycountry
import requests

from src.data_paths import (
    COUNTRY_BOUNDARIES_REL,
    EMISSIONS_ORIGIN_LOCATIONS_CSV,
    GEOCODE_OVERRIDES_JSON,
    NATIONAL_PER_CAPITA_JSON,
    REVERSE_GEOCODE_CACHE_JSON,
    TRAVEL_EMISSIONS_CACHE_JSON,
)
from src.emissions.offset_palette import OFFSET_CHOROPLETH_META
from src.geocoding.geocode import _extract_country_hints
from src.util.console import CONSOLE
from src.util.geo_math import haversine_km
from src.util.json_io import load_json, save_json

_MISSING_AFFILIATION_TOKENS = frozenset({"nan", "none", "<na>", "nat"})


def _clean_affiliation_value(value: Any) -> str:
    """Normalize affiliation fields; treat pandas NaN and literal 'nan' as missing."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if text.casefold() in _MISSING_AFFILIATION_TOKENS:
        return ""
    return text


def _row_text(row: Any, field: str) -> str:
    """Read a string field from a DataFrame row without tripping on pandas NA."""
    if isinstance(row, dict):
        value = row.get(field)
    else:
        value = row.get(field) if hasattr(row, "get") else getattr(row, field, None)
    return _clean_affiliation_value(value)


API_BASE_URL = "https://api.emissions.dev/v1/travel/emissions"
API_CONNECT_TIMEOUT_SECONDS = 15
API_READ_TIMEOUT_SECONDS = 90
API_MAX_RETRIES = 5
API_RETRY_BACKOFF_SECONDS = 3.0
API_RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
DEFAULT_DESTINATION_COUNTRY = "NZ"
DEFAULT_DESTINATION_LOCATION = "AKL"
DEFAULT_KEYS_PATH = Path("keys.yaml")
DEFAULT_TRAVEL_CACHE_PATH = TRAVEL_EMISSIONS_CACHE_JSON
MISSING_ROUTES_KEY_NAME = "fifth-emissions-dev"
DEFAULT_REVERSE_CACHE_PATH = REVERSE_GEOCODE_CACHE_JSON
DEFAULT_EMISSIONS_SITE_PATH = Path("js/emissions-data.js")
FAIR_PER_CAPITA_TONNES_CO2E_2030 = 2.1
FAIR_PER_CAPITA_TARGET_YEAR = 2030
FAIR_PER_CAPITA_KG_CO2E_2030 = FAIR_PER_CAPITA_TONNES_CO2E_2030 * 1000
UNEP_EMISSIONS_GAP_REPORT_2020_URL = "https://www.unep.org/emissions-gap-report-2020"
MIN_COUNTRY_ATTENDEES_FOR_CONTEXT = 3
MIN_NATIONAL_PER_CAPITA_TONNES = 0.2
DEFAULT_NATIONAL_PER_CAPITA_PATH = NATIONAL_PER_CAPITA_JSON
NATIONAL_PER_CAPITA_INDICATOR = "EN.GHG.CO2.PC.CE.AR5"
NATIONAL_PER_CAPITA_YEAR = 2024
WORLD_BANK_NATIONAL_PER_CAPITA_URL = (
    "https://data.worldbank.org/indicator/EN.GHG.CO2.PC.CE.AR5"
)
ILLUSTRATIVE_LOW_PER_CAPITA_COUNTRIES = ("VU", "TZ", "CM", "FJ", "PG")
ILLUSTRATIVE_HIGH_PER_CAPITA_COUNTRIES = ("US", "AU", "CA", "SA", "AE", "QA")
EMISSIONS_SOURCES = [
    {
        "id": "travel",
        "label": "Return-trip travel estimates",
        "url": "https://emissions.dev/docs/api/travel",
        "note": "emissions.dev Travel API (economy flights; shared car within 400 km of Auckland)",
    },
    {
        "id": "national_per_capita",
        "label": "National per-capita CO₂",
        "url": WORLD_BANK_NATIONAL_PER_CAPITA_URL,
        "note": (
            f"World Bank {NATIONAL_PER_CAPITA_INDICATOR}, {NATIONAL_PER_CAPITA_YEAR}, "
            "metric tonnes CO₂e per person (excl. LULUCF)"
        ),
    },
    {
        "id": "fair_per_capita_2030",
        "label": "UNEP fair per-capita budget (2030)",
        "url": UNEP_EMISSIONS_GAP_REPORT_2020_URL,
        "note": (
            "Emissions Gap Report 2020: ~2.1 t CO₂e per person per year by 2030 "
            "(fair-share mitigation benchmark)"
        ),
    },
]
# emissions.dev returns car `co2e` for the whole vehicle; `passengers` only sets its
# per_passenger split. Per-person car emissions = vehicle co2e / occupancy.
NZ_CAR_API_PASSENGERS = 2  # kept so cached car queries still match
NZ_CAR_OCCUPANCY_CENTRAL = 1.54  # NZTA research report 399 average occupancy
NZ_CAR_OCCUPANCY_LOW = 4  # full car: lowest per-person emissions
NZ_CAR_OCCUPANCY_HIGH = 1  # driving alone: highest
# NZ origins further than this (great-circle) from Auckland fly; closer ones drive.
NZ_CAR_MAX_DISTANCE_KM = 400.0
AUCKLAND_LAT = -36.8485
AUCKLAND_LON = 174.7633
# Flight origins for NZ attendees beyond NZ_CAR_MAX_DISTANCE_KM: nearest city with
# scheduled flights to Auckland. Named by city so emissions.dev resolves the airport
# (institution names such as "Victoria University of Wellington" were placed near Auckland).
NZ_FLIGHT_ORIGIN_CITIES: dict[str, tuple[float, float]] = {
    "Wellington": (-41.2865, 174.7762),
    "Christchurch": (-43.5321, 172.6362),
    "Dunedin": (-45.8788, 170.5028),
    "Queenstown": (-45.0312, 168.6626),
    "Invercargill": (-46.4132, 168.3538),
    "Nelson": (-41.2706, 173.2840),
    "Blenheim": (-41.5134, 173.9612),
    "Hokitika": (-42.7167, 170.9667),
    "Timaru": (-44.3970, 171.2550),
    "Palmerston North": (-40.3523, 175.6082),
    "Napier": (-39.4928, 176.9120),
}
# Car origins (within NZ_CAR_MAX_DISTANCE_KM): nearest town, so emissions.dev routes from
# a place it can resolve. Institution names were resolved hundreds of km off (or to Auckland).
NZ_CAR_ORIGIN_TOWNS: dict[str, tuple[float, float]] = {
    "Auckland": (AUCKLAND_LAT, AUCKLAND_LON),
    "Whangarei": (-35.7251, 174.3237),
    "Kerikeri": (-35.2268, 173.9474),
    "Hamilton": (-37.7870, 175.2793),
    "Tauranga": (-37.6878, 176.1651),
    "Rotorua": (-38.1368, 176.2497),
    "Taupo": (-38.6857, 176.0702),
    "Thames": (-37.1386, 175.5401),
    "Whitianga": (-36.8324, 175.7051),
    "New Plymouth": (-39.0556, 174.0752),
    "Whakatane": (-37.9530, 176.9906),
    "Gisborne": (-38.6623, 178.0176),
    "Napier": (-39.4928, 176.9120),
}
_NZ_KNOWN_CITY_COORDS = {**NZ_CAR_ORIGIN_TOWNS, **NZ_FLIGHT_ORIGIN_CITIES}
# Rough NZ bounding box (incl. Stewart Island, excl. Chathams): coordinates outside it
# belong to an overseas affiliation, so the person's NZ location is unknown.
_NZ_LAT_RANGE = (-47.5, -34.0)
_NZ_LON_RANGE = (166.0, 179.0)
NZ_UNKNOWN_LOCATION_CITY = "Wellington"  # capital, as for other country-level fallbacks
FLIGHT_BUSINESS_MULTIPLIER = 2.9
_query_count = 0


@dataclass(frozen=True)
class TravelEstimate:
    presenter: str
    affiliation: str
    transport_mode: str
    origin_country: str
    origin_location: str
    geocode_level: str | None
    co2e_kg: float
    co2e_low_kg: float
    co2e_high_kg: float
    distance_km: float | None
    passengers: int
    return_trip: bool
    query_used: dict[str, Any]


def _parse_keys_yaml(path: Path) -> dict[str, str]:
    """Minimal keys.yaml reader (avoids PyYAML dependency for simple key files)."""
    payload: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        value = value.strip().strip('"').strip("'")
        if key.strip():
            payload[key.strip()] = value
    return payload


def load_api_key(
    keys_path: Path = DEFAULT_KEYS_PATH, *, key_name: str | None = None
) -> str:
    """Load emissions.dev API key from env or keys.yaml."""

    def _api_key() -> str | None:
        """Get current emissions.dev API key from environmental variables (I've generated a few to get round rate limits)"""
        import os

        return os.environ.get("EMISSIONS_DEV_API_KEY") or os.environ.get(
            "EMISSIONS_API_KEY"
        )

    env_key = _api_key()
    if env_key:
        return env_key
    if not keys_path.exists():
        raise ValueError(
            f"Missing API key. Set EMISSIONS_DEV_API_KEY or create {keys_path} (see https://emissions.dev/register)."
        )
    try:
        import yaml

        payload = yaml.safe_load(keys_path.read_text(encoding="utf-8")) or {}
    except ImportError:
        payload = _parse_keys_yaml(keys_path)
    if key_name:
        value = payload.get(key_name)
        if value:
            return str(value).strip()
        raise ValueError(f"No {key_name} key found in {keys_path}")
    for name in (
        "emissions-dev",
        "emissions_dev",
        "emissions.dev",
        "second-emissions-dev",
        "third-emissions-dev",
        "fourth-emissions-dev",
        "fifth-emissions-dev",
    ):
        value = payload.get(name)
        if value:
            return str(value).strip()
    raise ValueError(f"No emissions-dev key found in {keys_path}")


def api_query_count() -> int:
    return _query_count


def _route_key(origin_country: str, origin_location: str, transport_mode: str) -> str:
    return "|".join(
        [
            origin_country.strip().upper(),
            origin_location.strip().casefold(),
            transport_mode.strip().casefold(),
        ]
    )


def _cache_key(params: dict[str, Any]) -> str:
    serialized = json.dumps(params, sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _country_name_to_alpha2(country_name: str) -> str | None:
    try:
        return pycountry.countries.lookup(country_name).alpha_2
    except LookupError:
        return None


def _origin_geo_from_row(row: Any) -> dict[str, str]:
    """Derive emissions.dev origin country/location from affiliation metadata."""
    affiliation = _row_text(row, "affiliation")
    hints = _extract_country_hints(affiliation)
    country_code = _row_text(row, "country_code").upper()
    if not country_code and hints:
        country_code = _country_name_to_alpha2(hints[0]) or ""
    if not country_code:
        parts = [part.strip() for part in affiliation.split(",") if part.strip()]
        if parts:
            country_code = _country_name_to_alpha2(parts[-1]) or ""
    formatted = _row_text(row, "formatted_address")
    geocode_level = str(row.get("geocode_level") or "").strip().casefold()
    if geocode_level == "country" and hints:
        location_name = hints[0]
    elif formatted:
        location_name = formatted.split(",")[0].strip()
    elif hints:
        location_name = hints[0]
    else:
        location_name = affiliation.split(",")[0].strip() if affiliation else "Unknown"
    if not country_code:
        country_code = "Unknown"
    return {"country_code": country_code, "location_name": location_name or "Unknown"}


def load_origin_location_fixes(
    path: Path = EMISSIONS_ORIGIN_LOCATIONS_CSV,
) -> dict[tuple[str, str], str]:
    """(origin_country, origin_location) -> place name emissions.dev resolves correctly.

    Written by scripts/pipeline/fix_emissions_origins.py (status fixed/improved) or by hand (manual).
    """
    if not path.exists():
        return {}
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    fixes: dict[tuple[str, str], str] = {}
    for row in frame.itertuples(index=False):
        query = str(getattr(row, "query_location", "") or "").strip()
        if str(getattr(row, "status", "")).strip() in {"fixed", "improved", "manual"} and query:
            fixes[(str(row.origin_country).strip(), str(row.origin_location).strip())] = query
    return fixes


def load_attendee_legs(
    talks_geo: pd.DataFrame, *, show_progress: bool = False
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return one travel leg per presenter with a geocoded affiliation."""
    from src.emissions.origin_country import (
        country_from_affiliation,
        resolve_origin_country,
    )
    from src.registry.affiliation_registry import parse_affiliation_parts
    from src.registry.person_registry import DEFAULT_REGISTRY_PATH, load_person_registry
    from src.sources.delegates import (
        country_to_iso2,
        delegate_org_country_for_row,
        delegate_person_key,
        emissions_origin_override_for_row,
        is_emissions_excluded,
        load_delegates,
        normalize_person_name,
    )

    delegate_rows = load_delegates(refresh=False)
    registry_people = load_person_registry(DEFAULT_REGISTRY_PATH)
    registry_countries = {
        normalize_person_name(str(row["canonical_name"])): str(
            row.get("country") or ""
        ).strip()
        for _, row in registry_people.iterrows()
        if str(row.get("canonical_name") or "").strip()
    }
    delegate_countries = {
        normalize_person_name(str(row["full_name"])): delegate_org_country_for_row(row)[
            1
        ]
        for _, row in delegate_rows.iterrows()
        if str(row.get("full_name") or "").strip()
    }
    delegate_countries_by_key: dict[str, str] = {}
    for _, row in delegate_rows.iterrows():
        name = str(row.get("full_name") or "").strip()
        if not name:
            continue
        country = delegate_org_country_for_row(row)[1]
        if not country:
            continue
        person_key = str(row.get("person_key") or "").strip()
        if not person_key:
            affiliation = str(row.get("affiliation") or "").strip()
            person_key = delegate_person_key(name, affiliation=affiliation)
        if person_key.startswith("icrs-p-"):
            delegate_countries_by_key[person_key] = country
    dedupe_cols = _attendee_dedupe_columns(talks_geo)
    sort_cols = [*dedupe_cols]
    if "geocode_level" in talks_geo.columns:
        sort_cols.append("geocode_level")
    attendees = (
        talks_geo.dropna(subset=["latitude", "longitude"])
        .sort_values(sort_cols, na_position="last")
        .drop_duplicates(subset=dedupe_cols, keep="first")
        .copy()
    )
    origin_location_fixes = load_origin_location_fixes()
    rows: list[dict[str, Any]] = []
    for _, row in attendees.iterrows():
        geo = _origin_geo_from_row(row)
        origin_country, origin_location = _origin_from_attendee(
            row["affiliation"], geo, geocode_level=row.get("geocode_level")
        )
        affiliation_text = _row_text(row, "affiliation")
        presenter = str(row.get("presenter") or "").strip()
        person_key = str(row.get("person_key") or "").strip()
        if not person_key:
            person_key = delegate_person_key(presenter, affiliation=affiliation_text)
        if is_emissions_excluded(presenter, person_key):
            continue
        delegate_country = (
            delegate_countries_by_key.get(person_key)
            or delegate_countries.get(normalize_person_name(presenter))
            or registry_countries.get(normalize_person_name(presenter))
            or ""
        )
        delegate_country_code = country_to_iso2(delegate_country) or ""
        emissions_override = emissions_origin_override_for_row(
            {"full_name": presenter, "presenter": presenter}
        )
        if emissions_override:
            override_country, override_city = emissions_override
            origin_country = country_to_iso2(override_country) or override_country
            if override_city:
                origin_location = override_city
        else:
            resolved = resolve_origin_country(
                affiliation=affiliation_text,
                existing=str(origin_country or ""),
                delegate_country=delegate_country,
                delegate_country_code=delegate_country_code,
            )
            if resolved:
                origin_country = resolved
            elif str(origin_country).upper() in {"", "UNKNOWN"}:
                origin_country = country_from_affiliation(affiliation_text)
            if delegate_country and str(origin_country).upper() in {"", "UNKNOWN"}:
                origin_country = country_to_iso2(delegate_country) or delegate_country
            affiliation_iso = country_from_affiliation(affiliation_text)
            if (
                delegate_country_code
                and re.fullmatch("[A-Z]{2}", str(origin_country or ""))
                and affiliation_iso
                and str(origin_country).upper() == delegate_country_code
                and str(origin_country).upper() != affiliation_iso
            ):
                from src.geocoding.capital_coords import resolve_capital_fallback
                from src.registry.affiliation_registry import parse_affiliation_parts

                org_name, _ = parse_affiliation_parts(affiliation_text)
                if org_name and delegate_country:
                    fallback = resolve_capital_fallback(org_name, delegate_country)
                    if fallback:
                        origin_location = fallback[0]
        country_code = _row_text(row, "country_code").upper()
        if country_code and (not re.fullmatch("[A-Z]{2}", str(origin_country or ""))):
            origin_country = country_code
        if not re.fullmatch("[A-Z]{2}", str(origin_country or "")):
            _, parts_country = parse_affiliation_parts(affiliation_text)
            if parts_country:
                origin_country = country_to_iso2(
                    parts_country
                ) or country_from_affiliation(affiliation_text)
        if _looks_like_coordinates(origin_location):
            origin_location = affiliation_text.split(",")[0].strip() or origin_location
        if (
            str(origin_country).upper() == "AU"
            and "sydney" in str(origin_location or "").casefold()
            and ("university" in str(origin_location or "").casefold())
        ):
            origin_location = "Sydney"
        if emissions_override:
            # Distance from the override city, not the (possibly overseas) affiliation;
            # an unlisted city has no coordinates and falls back like an unknown location.
            origin_lat, origin_lon = _NZ_KNOWN_CITY_COORDS.get(
                str(emissions_override[1] or "").strip(), (None, None)
            )
        else:
            origin_lat, origin_lon = row.get("latitude"), row.get("longitude")
        transport_mode, nz_origin_city = _transport_mode_for_origin(
            str(origin_country or ""), origin_lat, origin_lon
        )
        if nz_origin_city and not (
            emissions_override and str(emissions_override[1] or "").strip() in _NZ_KNOWN_CITY_COORDS
        ):
            origin_location = nz_origin_city
        if transport_mode == "flight":
            origin_location = origin_location_fixes.get(
                (str(origin_country or ""), str(origin_location or "")), origin_location
            )
        row_data: dict[str, Any] = {
            "presenter": row["presenter"],
            "affiliation": affiliation_text,
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "geocode_level": row.get("geocode_level"),
            "origin_country": origin_country,
            "origin_location": origin_location,
            "transport_mode": transport_mode,
        }
        if person_key.startswith("icrs-p-"):
            row_data["person_key"] = person_key
        rows.append(row_data)
    legs = pd.DataFrame(rows)
    if "person_key" in legs.columns:
        present_keys = set(legs["person_key"].astype(str).str.strip())
        missing = talks_geo.loc[
            ~talks_geo["person_key"].astype(str).str.strip().isin(present_keys),
            "presenter",
        ].drop_duplicates()
    else:
        missing = talks_geo.loc[
            ~talks_geo["presenter"].isin(legs["presenter"]), "presenter"
        ].drop_duplicates()
    return (legs, pd.DataFrame({"presenter": missing}))


def _leg_coordinate_columns(legs: pd.DataFrame) -> pd.DataFrame:
    """One lat/lon row per attendee; never collapse homonyms that share a presenter name."""
    cols = ["presenter", "affiliation", "latitude", "longitude"]
    if (
        "person_key" in legs.columns
        and legs["person_key"].astype(str).str.startswith("icrs-p-").any()
    ):
        cols = ["person_key", *cols]
        subset = ["person_key"]
    else:
        subset = ["presenter", "affiliation"]
    return legs[cols].drop_duplicates(subset=subset)


def _attendee_dedupe_columns(frame: pd.DataFrame) -> list[str]:
    if (
        "person_key" in frame.columns
        and frame["person_key"].astype(str).str.startswith("icrs-p-").any()
    ):
        return ["person_key"]
    return ["presenter", "affiliation"]


def _looks_like_coordinates(value: str) -> bool:
    return bool(re.fullmatch("-?\\d+\\.\\d+,-?\\d+\\.\\d+", value.strip()))


def _emissions_location_key(affiliation: str) -> str:
    """Group map pins by org+delegate country so foreign-delegate anchors stay separate."""
    from src.registry.affiliation_registry import parse_affiliation_parts

    affiliation = str(affiliation or "").strip()
    if not affiliation:
        return ""
    organisation, country = parse_affiliation_parts(affiliation)
    if organisation and country:
        return f"{organisation.strip().casefold()}|{country.strip().casefold()}"
    from src.geocoding.geocode import canonical_affiliation_key

    return canonical_affiliation_key(affiliation).casefold()


def _origin_from_attendee(
    affiliation: str, geo: dict[str, str], *, geocode_level: str | None
) -> tuple[str, str]:
    """Resolve emissions.dev origin country (ISO-2) and city/location label."""
    from src.geocoding.capital_coords import (
        organisation_country_mismatch,
        resolve_capital_fallback,
    )
    from src.geocoding.geocode import affiliation_base_name
    from src.sources.delegates import country_to_iso2

    affiliation_text = "" if pd.isna(affiliation) else str(affiliation)
    parts = [part.strip() for part in affiliation_text.split(",") if part.strip()]
    delegate_country = parts[-1] if len(parts) >= 2 else ""
    org_name = parts[0] if len(parts) >= 2 else affiliation_base_name(affiliation_text)
    country_code = (geo.get("country_code") or "").upper()
    if delegate_country:
        delegate_iso = country_to_iso2(delegate_country)
        if delegate_iso:
            country_code = delegate_iso
    use_capital = str(geocode_level or "").strip().casefold() == "country" or (
        delegate_country and organisation_country_mismatch(org_name, delegate_country)
    )
    if use_capital and delegate_country:
        fallback = resolve_capital_fallback(org_name, delegate_country)
        if fallback:
            city, _, _, _ = fallback
            return (
                country_code or country_to_iso2(delegate_country) or "Unknown",
                city,
            )
    hints = _extract_country_hints(affiliation_text)
    location_name = (geo.get("location_name") or "").strip()
    if delegate_country:
        country_name = delegate_country
    elif hints:
        country_name = hints[-1]
    else:
        country_name = None
    if not country_code and country_name:
        country_code = _country_name_to_alpha2(country_name) or ""
    if not country_code:
        country_code = "Unknown"
    if location_name and (not _looks_like_coordinates(location_name)):
        origin_location = location_name.split(",")[0].strip() or location_name
    elif org_name and delegate_country:
        origin_location = org_name
    elif country_name:
        origin_location = country_name
    else:
        origin_location = location_name or "Unknown"
    return (country_code, origin_location)


def _query_travel_emissions(
    params: dict[str, Any],
    *,
    api_key: str,
    cache: dict[str, Any],
    cache_path: Path,
    pause_seconds: float,
) -> dict[str, Any]:
    global _query_count
    key = _cache_key(params)
    if key in cache:
        return cache[key]
    last_error: Exception | None = None
    route_label = f"{params.get('origin_country')} · {params.get('origin_location')}"
    for attempt in range(API_MAX_RETRIES):
        try:
            response = requests.get(
                API_BASE_URL,
                params=params,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=(API_CONNECT_TIMEOUT_SECONDS, API_READ_TIMEOUT_SECONDS),
            )
            if response.status_code in API_RETRY_STATUS_CODES:
                raise requests.HTTPError(
                    f"{response.status_code} from emissions.dev", response=response
                )
            response.raise_for_status()
            payload = response.json()
            cache[key] = payload
            save_json(cache_path, cache)
            _query_count += 1
            time.sleep(pause_seconds)
            return payload
        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
        ) as exc:
            last_error = exc
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status not in API_RETRY_STATUS_CODES:
                raise
            last_error = exc
        if attempt < API_MAX_RETRIES - 1:
            wait = API_RETRY_BACKOFF_SECONDS * 2**attempt
            CONSOLE.print(
                f"[yellow]API error for {route_label} (attempt {attempt + 1}/{API_MAX_RETRIES}): {last_error}. Retrying in {wait:.0f}s…[/]"
            )
            time.sleep(wait)
    assert last_error is not None
    raise last_error


def _nearest(places: dict[str, tuple[float, float]], lat: float, lon: float) -> str:
    return min(places, key=lambda name: haversine_km(lat, lon, *places[name]))


def _transport_mode_for_origin(
    origin_country: str, latitude: Any, longitude: Any
) -> tuple[str, str | None]:
    """Return (transport_mode, NZ origin town/city or None).

    NZ origins within NZ_CAR_MAX_DISTANCE_KM of Auckland drive from the nearest listed
    town; further ones fly from the nearest listed city. NZ origins whose coordinates are
    missing or overseas (an overseas affiliation) use NZ_UNKNOWN_LOCATION_CITY.
    """
    if origin_country != DEFAULT_DESTINATION_COUNTRY:
        return "flight", None
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        lat = lon = float("nan")
    in_nz = (
        _NZ_LAT_RANGE[0] <= lat <= _NZ_LAT_RANGE[1]
        and _NZ_LON_RANGE[0] <= lon <= _NZ_LON_RANGE[1]
    )  # False for NaN
    if not in_nz:
        lat, lon = NZ_FLIGHT_ORIGIN_CITIES[NZ_UNKNOWN_LOCATION_CITY]
    if haversine_km(lat, lon, AUCKLAND_LAT, AUCKLAND_LON) <= NZ_CAR_MAX_DISTANCE_KM:
        return "car", _nearest(NZ_CAR_ORIGIN_TOWNS, lat, lon)
    return "flight", _nearest(NZ_FLIGHT_ORIGIN_CITIES, lat, lon)


def _extract_co2e(payload: dict[str, Any]) -> tuple[float, float | None]:
    attrs = payload["data"]["attributes"]
    emissions = attrs["emissions"]
    distance = attrs.get("route", {}).get("total_distance_km")
    return (float(emissions["co2e"]), None if distance is None else float(distance))


def _route_emissions(
    payload: dict[str, Any], transport_mode: str
) -> tuple[float, float, float, float | None]:
    """Per-person (central, low, high) kg CO2e and distance for one cached API response."""
    co2e, distance_km = _extract_co2e(payload)
    if transport_mode == "car":
        # co2e is for the whole vehicle; share it between occupants.
        return (
            co2e / NZ_CAR_OCCUPANCY_CENTRAL,
            co2e / NZ_CAR_OCCUPANCY_LOW,
            co2e / NZ_CAR_OCCUPANCY_HIGH,
            distance_km,
        )
    return (co2e, co2e, co2e * FLIGHT_BUSINESS_MULTIPLIER, distance_km)


def _central_params_for_route(
    origin_country: str, origin_location: str, transport_mode: str
) -> dict[str, Any]:
    base = {
        "origin_country": origin_country,
        "origin_location": origin_location,
        "destination_country": DEFAULT_DESTINATION_COUNTRY,
        "destination_location": "Auckland",
        "return_trip": "true",
        "passengers": 1,
    }
    if transport_mode == "car":
        return {
            **base,
            "transport_mode": "car",
            "passengers": NZ_CAR_API_PASSENGERS,
            "vehicle_type": "average",
        }
    return {**base, "transport_mode": "flight", "cabin_class": "economy"}


def estimate_unique_routes(
    legs: pd.DataFrame,
    *,
    api_key: str,
    travel_cache_path: Path = DEFAULT_TRAVEL_CACHE_PATH,
    pause_seconds: float = 0.2,
    show_progress: bool = True,
    limit: int | None = None,
    missing_only: bool = True,
) -> pd.DataFrame:
    """Query emissions.dev once per unique origin route (efficient for API quotas)."""
    cache = load_json(travel_cache_path, default={})
    routes = (
        legs.drop_duplicates(
            subset=["origin_country", "origin_location", "transport_mode"]
        )
        .sort_values(["transport_mode", "origin_country", "origin_location"])
        .reset_index(drop=True)
    )
    routes = routes[
        routes["origin_country"].astype(str).str.fullmatch("[A-Z]{2}", na=False)
    ].reset_index(drop=True)
    if missing_only:
        pending: list[pd.Series] = []
        for route in routes.itertuples(index=False):
            params = _central_params_for_route(
                str(route.origin_country),
                str(route.origin_location),
                str(route.transport_mode),
            )
            if _cache_key(params) not in cache:
                pending.append(pd.Series(route._asdict()))
        routes = (
            pd.DataFrame(pending) if pending else pd.DataFrame(columns=routes.columns)
        )
    if limit is not None:
        routes = routes.head(limit)
    rows: list[dict[str, Any]] = []
    if show_progress:
        from rich.progress import (
            BarColumn,
            MofNCompleteColumn,
            Progress,
            SpinnerColumn,
            TextColumn,
            TimeElapsedColumn,
            TimeRemainingColumn,
        )

        progress = Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
            console=CONSOLE,
        )
    else:
        progress = None
    if progress is not None:
        with progress:
            task_id = progress.add_task("Querying emissions.dev", total=len(routes))
            for route in routes.itertuples(index=False):
                progress.update(
                    task_id,
                    description=f"[cyan]{route.origin_country} · {str(route.origin_location)[:28]}[/]",
                )
                rows.append(
                    _estimate_route_row(
                        route._asdict(),
                        api_key=api_key,
                        cache=cache,
                        cache_path=travel_cache_path,
                        pause_seconds=pause_seconds,
                    )
                )
                progress.advance(task_id)
    else:
        for route in routes.itertuples(index=False):
            rows.append(
                _estimate_route_row(
                    route._asdict(),
                    api_key=api_key,
                    cache=cache,
                    cache_path=travel_cache_path,
                    pause_seconds=pause_seconds,
                )
            )
    return pd.DataFrame(rows)


def routes_from_travel_cache(
    legs: pd.DataFrame, *, travel_cache_path: Path = DEFAULT_TRAVEL_CACHE_PATH
) -> pd.DataFrame:
    """Build route emissions rows using only entries already in the travel cache."""
    cache = load_json(travel_cache_path, default={})
    routes = (
        legs.drop_duplicates(
            subset=["origin_country", "origin_location", "transport_mode"]
        )
        .sort_values(["transport_mode", "origin_country", "origin_location"])
        .reset_index(drop=True)
    )
    rows: list[dict[str, Any]] = []
    for route in routes.itertuples(index=False):
        params = _central_params_for_route(
            str(route.origin_country),
            str(route.origin_location),
            str(route.transport_mode),
        )
        payload = cache.get(_cache_key(params))
        if not payload:
            continue
        central_co2e, low_co2e, high_co2e, distance_km = _route_emissions(
            payload, str(route.transport_mode)
        )
        rows.append(
            {
                "route_key": _route_key(
                    str(route.origin_country),
                    str(route.origin_location),
                    str(route.transport_mode),
                ),
                "origin_country": route.origin_country,
                "origin_location": route.origin_location,
                "transport_mode": route.transport_mode,
                "co2e_kg": central_co2e,
                "co2e_low_kg": low_co2e,
                "co2e_high_kg": high_co2e,
                "distance_km": distance_km,
                "query_used": params,
            }
        )
    return pd.DataFrame(rows)


def routes_missing_from_cache(
    legs: pd.DataFrame, *, travel_cache_path: Path = DEFAULT_TRAVEL_CACHE_PATH
) -> int:
    """Count unique routes in legs that are not yet in the travel emissions cache."""
    cache = load_json(travel_cache_path, default={})
    routes = legs.drop_duplicates(
        subset=["origin_country", "origin_location", "transport_mode"]
    )
    missing = 0
    for route in routes.itertuples(index=False):
        params = _central_params_for_route(
            str(route.origin_country),
            str(route.origin_location),
            str(route.transport_mode),
        )
        if _cache_key(params) not in cache:
            missing += 1
    return missing


def _estimate_route_row(
    route: dict[str, Any],
    *,
    api_key: str,
    cache: dict[str, Any],
    cache_path: Path,
    pause_seconds: float,
) -> dict[str, Any]:
    params = _central_params_for_route(
        str(route["origin_country"]),
        str(route["origin_location"]),
        str(route["transport_mode"]),
    )
    payload = _query_travel_emissions(
        params,
        api_key=api_key,
        cache=cache,
        cache_path=cache_path,
        pause_seconds=pause_seconds,
    )
    central_co2e, low_co2e, high_co2e, distance_km = _route_emissions(
        payload, str(route["transport_mode"])
    )
    return {
        "route_key": _route_key(
            str(route["origin_country"]),
            str(route["origin_location"]),
            str(route["transport_mode"]),
        ),
        "origin_country": route["origin_country"],
        "origin_location": route["origin_location"],
        "transport_mode": route["transport_mode"],
        "co2e_kg": central_co2e,
        "co2e_low_kg": low_co2e,
        "co2e_high_kg": high_co2e,
        "distance_km": distance_km,
        "query_used": params,
    }


def attach_route_emissions(legs: pd.DataFrame, routes: pd.DataFrame) -> pd.DataFrame:
    legs = legs.copy()
    legs["route_key"] = legs.apply(
        lambda row: _route_key(
            row["origin_country"], row["origin_location"], row["transport_mode"]
        ),
        axis=1,
    )
    merged = legs.merge(
        routes[["route_key", "co2e_kg", "co2e_low_kg", "co2e_high_kg", "distance_km"]],
        on="route_key",
        how="left",
    )
    return merged


def _load_national_per_capita(
    path: Path = DEFAULT_NATIONAL_PER_CAPITA_PATH,
) -> dict[str, Any]:
    if not path.exists():
        return {"meta": {}, "countries": {}}
    return load_json(path, default={})


def _build_emissions_context(
    estimates: pd.DataFrame, total_co2e_kg: float
) -> dict[str, Any]:
    """Comparisons for the emissions tab (fair per-capita budget, national multipliers)."""
    national_data = _load_national_per_capita()
    national_by_iso2 = national_data.get("countries", {})
    national_meta = national_data.get("meta", {})
    by_country = (
        estimates.groupby("origin_country")
        .agg(
            attendee_count=("presenter", "count"),
            co2e_per_attendee_kg=("co2e_kg", "mean"),
        )
        .reset_index()
    )
    by_country = by_country[
        by_country["attendee_count"] >= MIN_COUNTRY_ATTENDEES_FOR_CONTEXT
    ].copy()
    by_country["national_tonnes_per_capita"] = by_country["origin_country"].map(
        lambda code: national_by_iso2.get(str(code), {}).get("tonnes_co2e_per_capita")
    )
    by_country = by_country.dropna(subset=["national_tonnes_per_capita"])
    by_country = by_country[
        by_country["national_tonnes_per_capita"] >= MIN_NATIONAL_PER_CAPITA_TONNES
    ]
    by_country["national_kg_per_capita"] = (
        by_country["national_tonnes_per_capita"] * 1000
    )
    by_country["ratio_vs_national_annual"] = (
        by_country["co2e_per_attendee_kg"] / by_country["national_kg_per_capita"]
    )
    context: dict[str, Any] = {
        "fair_budget_person_years": round(total_co2e_kg / FAIR_PER_CAPITA_KG_CO2E_2030),
        "fair_per_capita_tonnes_2030": FAIR_PER_CAPITA_TONNES_CO2E_2030,
        "fair_per_capita_target_year": FAIR_PER_CAPITA_TARGET_YEAR,
        "per_attendee_kg": round(total_co2e_kg / max(len(estimates), 1), 1),
        "country_avg_min_attendees": MIN_COUNTRY_ATTENDEES_FOR_CONTEXT,
        "national_per_capita_year": national_meta.get("year", NATIONAL_PER_CAPITA_YEAR),
        "sources": EMISSIONS_SOURCES,
    }
    if not by_country.empty:
        lowest_pc = by_country.sort_values("national_tonnes_per_capita").iloc[0]
        highest_pc = by_country.sort_values("national_tonnes_per_capita").iloc[-1]
        context["lowest_national_per_capita"] = _country_per_capita_comparison_row(
            lowest_pc
        )
        context["highest_national_per_capita"] = _country_per_capita_comparison_row(
            highest_pc
        )
        conf_avg_kg = context["per_attendee_kg"]
        if national_meta:
            for key, row in (
                ("conference_vs_lowest_national", lowest_pc),
                ("conference_vs_highest_national", highest_pc),
            ):
                context[key] = {
                    "origin_country": str(row["origin_country"]),
                    "national_tonnes_per_capita": round(
                        float(row["national_tonnes_per_capita"]), 3
                    ),
                    "conference_per_attendee_kg": conf_avg_kg,
                    "ratio_vs_national_annual": round(
                        conf_avg_kg / float(row["national_kg_per_capita"]), 2
                    ),
                }
        present = set(estimates["origin_country"].astype(str))
        illustrative: list[dict[str, Any]] = []
        for iso2 in ILLUSTRATIVE_LOW_PER_CAPITA_COUNTRIES:
            if iso2 in present and iso2 in national_by_iso2:
                illustrative.append(
                    _illustrative_per_capita_row(
                        iso2,
                        national_by_iso2[iso2],
                        conf_avg_kg,
                        role="illustrative_low",
                    )
                )
                break
        for iso2 in ILLUSTRATIVE_HIGH_PER_CAPITA_COUNTRIES:
            if iso2 in present and iso2 in national_by_iso2:
                illustrative.append(
                    _illustrative_per_capita_row(
                        iso2,
                        national_by_iso2[iso2],
                        conf_avg_kg,
                        role="illustrative_high",
                    )
                )
                break
        if illustrative:
            context["illustrative_per_capita"] = illustrative
    return context


def _illustrative_per_capita_row(
    iso2: str,
    national_row: dict[str, Any],
    conference_per_attendee_kg: float,
    *,
    role: str,
) -> dict[str, Any]:
    tonnes = float(national_row["tonnes_co2e_per_capita"])
    national_kg = tonnes * 1000
    return {
        "role": role,
        "origin_country": iso2,
        "national_tonnes_per_capita": round(tonnes, 3),
        "national_kg_per_capita": round(national_kg, 1),
        "conference_per_attendee_kg": conference_per_attendee_kg,
        "ratio_vs_national_annual": round(conference_per_attendee_kg / national_kg, 2),
    }


def _country_per_capita_comparison_row(row: pd.Series) -> dict[str, Any]:
    return {
        "origin_country": str(row["origin_country"]),
        "co2e_per_attendee_kg": round(float(row["co2e_per_attendee_kg"]), 1),
        "attendee_count": int(row["attendee_count"]),
        "national_tonnes_per_capita": round(
            float(row["national_tonnes_per_capita"]), 3
        ),
        "national_kg_per_capita": round(float(row["national_kg_per_capita"]), 1),
        "ratio_vs_national_annual": round(float(row["ratio_vs_national_annual"]), 2),
    }


def summarize_travel_emissions(
    estimates: pd.DataFrame,
    *,
    missing_count: int,
    total_presenters: int,
    unique_routes: int | None = None,
    api_queries: int | None = None,
    attendee_label: str = "speakers",
    exclusion_note: str = "Speakers without geocoded affiliations are excluded from totals.",
) -> dict[str, Any]:
    country_level = (
        estimates["geocode_level"].eq("country").sum()
        if "geocode_level" in estimates.columns
        else 0
    )
    by_country = (
        estimates.groupby("origin_country")
        .agg(
            co2e_kg=("co2e_kg", "sum"),
            co2e_low_kg=("co2e_low_kg", "sum"),
            co2e_high_kg=("co2e_high_kg", "sum"),
            attendee_count=("presenter", "count"),
            co2e_per_attendee_kg=("co2e_kg", "mean"),
        )
        .reset_index()
        .sort_values("co2e_kg", ascending=False)
    )
    by_country["co2e_per_attendee_kg"] = by_country["co2e_per_attendee_kg"].round(1)
    by_affiliation = (
        estimates.groupby("affiliation")[["co2e_kg", "co2e_low_kg", "co2e_high_kg"]]
        .sum()
        .reset_index()
        .sort_values("co2e_kg", ascending=False)
    )
    summary = {
        "attendees_estimated": len(estimates),
        "attendees_missing_location": int(missing_count),
        "unique_presenters": int(total_presenters),
        "unique_routes_queried": int(unique_routes or 0),
        "api_queries_used": int(api_queries or 0),
        "destination": {
            "country": DEFAULT_DESTINATION_COUNTRY,
            "location": DEFAULT_DESTINATION_LOCATION,
        },
        "assumptions": {
            "non_nz_transport": "return economy flight to Auckland",
            "nz_transport": (
                f"New Zealand attendees within {NZ_CAR_MAX_DISTANCE_KM:.0f} km of Auckland: "
                f"return shared car trip at {NZ_CAR_OCCUPANCY_CENTRAL} average occupancy. "
                "Further away: return economy flight from the nearest city."
            ),
            "flight_business_multiplier": FLIGHT_BUSINESS_MULTIPLIER,
            "return_trip": True,
            "api_strategy": "one emissions.dev query per unique origin route",
        },
        "co2e_kg": float(estimates["co2e_kg"].sum()),
        "co2e_low_kg": float(estimates["co2e_low_kg"].sum()),
        "co2e_high_kg": float(estimates["co2e_high_kg"].sum()),
        "co2e_tonnes": float(estimates["co2e_kg"].sum() / 1000),
        "by_transport_mode": estimates.groupby("transport_mode")[
            ["co2e_kg", "co2e_low_kg", "co2e_high_kg"]
        ]
        .sum()
        .reset_index()
        .to_dict(orient="records"),
        "by_country": by_country.to_dict(orient="records"),
        "by_affiliation": by_affiliation.head(50).to_dict(orient="records"),
        "context": _build_emissions_context(
            estimates, float(estimates["co2e_kg"].sum())
        ),
        "uncertainty": {
            "missing_location_presenters": int(missing_count),
            "country_level_origins": int(country_level),
            "flight_business_multiplier": FLIGHT_BUSINESS_MULTIPLIER,
            "notes": [exclusion_note] if exclusion_note else [],
        },
        "attendee_label": attendee_label,
    }
    return summary


def _build_emissions_locations(
    estimates: pd.DataFrame, legs: pd.DataFrame
) -> list[dict[str, Any]]:
    from src.geocoding.geocode import (
        _institution_rule,
        _lookup_override,
        affiliation_base_name,
        affiliation_display_name,
    )

    overrides = load_json(GEOCODE_OVERRIDES_JSON)
    country_centroids = {
        (-24.776109, 134.755),
        (54.702354, -3.276575),
        (-41.500083, 172.834408),
    }

    def _best_lat_lon(key: str, group: pd.DataFrame) -> tuple[float, float] | None:
        override = _lookup_override(key, overrides)
        if override is not None and override.get("latitude") is not None:
            return (float(override["latitude"]), float(override["longitude"]))
        valid = group.dropna(subset=["latitude", "longitude"])
        if valid.empty:
            return None
        lat_rounded = valid["latitude"].astype(float).round(6)
        lon_rounded = valid["longitude"].astype(float).round(6)
        pairs: dict[tuple[float, float], int] = {}
        for lat, lon in zip(lat_rounded, lon_rounded, strict=False):
            coord = (float(lat), float(lon))
            if coord in country_centroids:
                continue
            pairs[coord] = pairs.get(coord, 0) + 1
        if pairs:
            return max(pairs.items(), key=lambda item: item[1])[0]
        return (float(valid["latitude"].iloc[0]), float(valid["longitude"].iloc[0]))

    leg_cols = _leg_coordinate_columns(legs)
    merged = estimates.merge(leg_cols, on=["presenter", "affiliation"], how="left")
    clean_affiliations = merged["affiliation"].map(_clean_affiliation_value)
    merged = merged.assign(
        _affiliation_key=clean_affiliations.map(_emissions_location_key)
    )
    display_name: dict[str, str] = {}
    for affiliation in clean_affiliations.drop_duplicates():
        if pd.isna(affiliation):
            continue
        affiliation_text = str(affiliation)
        key = _emissions_location_key(affiliation_text)
        rule = _institution_rule(affiliation_text)
        preferred = (
            affiliation_display_name(affiliation_text)
            or (rule.get("canonical") if rule else None)
            or affiliation_base_name(affiliation_text)
            or affiliation_text
        )
        existing = display_name.get(key)
        if not existing or len(preferred) > len(existing):
            display_name[key] = preferred
    rows: list[dict[str, Any]] = []
    key_to_id: dict[str, str] = {}
    from src.registry.affiliation_registry import (
        _make_affiliation,
        parse_affiliation_parts,
    )

    for index, (key, group) in enumerate(
        sorted(merged.groupby("_affiliation_key", sort=True)), start=1
    ):
        coords = _best_lat_lon(key, group)
        if coords is None:
            continue
        lat_value, lon_value = coords
        co2e_kg = float(group["co2e_kg"].sum())
        co2e_low_kg = float(group["co2e_low_kg"].sum())
        co2e_high_kg = float(group["co2e_high_kg"].sum())
        attendees = len(group)
        loc_id = f"emis-loc-{index:04d}"
        key_to_id[key] = loc_id
        affiliation_label = display_name.get(key, key)
        for raw_affiliation in group["affiliation"].dropna().unique():
            organisation, country = parse_affiliation_parts(str(raw_affiliation))
            if organisation and country and "," not in affiliation_label:
                affiliation_label = _make_affiliation(affiliation_label, country)
                break
        rows.append(
            {
                "id": loc_id,
                "affiliation": affiliation_label,
                "lat": lat_value,
                "lon": lon_value,
                "speaker_count": attendees,
                "travel_attendees": attendees,
                "co2e_kg": round(co2e_kg, 1),
                "co2e_low_kg": round(co2e_low_kg, 1),
                "co2e_high_kg": round(co2e_high_kg, 1),
                "co2e_per_speaker_kg": round(co2e_kg / max(attendees, 1), 1),
                "distance_km": None,
            }
        )
    return (rows, key_to_id)


def _stable_attendee_id(
    name: str,
    location_id: str = "",
    *,
    person_key: str = "",
    affiliation: str = "",
) -> str:
    """Stable offset id that does not depend on sequential emis-loc-* numbers.

    Prefer registry person_key. Fall back to name|affiliation, then legacy
    name|location_id only if affiliation is missing.
    """
    person_key = str(person_key or "").strip()
    if person_key.startswith("icrs-p-"):
        key = person_key.casefold()
    else:
        name_part = str(name or "").strip().casefold()
        affiliation_part = str(affiliation or "").strip().casefold()
        if name_part and affiliation_part:
            key = f"{name_part}|{affiliation_part}"
        else:
            key = f"{name_part}|{str(location_id or '').strip()}"
    hash_value = 2166136261
    for char in key:
        hash_value ^= ord(char)
        hash_value = hash_value * 16777619 & 4294967295
    return f"offset-{hash_value:08x}"


def _build_emissions_attendees(
    estimates: pd.DataFrame,
    legs: pd.DataFrame,
    key_to_id: dict[str, str],
    *,
    country_to_cluster: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    from src.geocoding.geocode import affiliation_display_name

    leg_cols = _leg_coordinate_columns(legs)
    estimate_cols = ["presenter", "affiliation", "co2e_kg"]
    if "origin_country" in estimates.columns:
        estimate_cols.append("origin_country")
    merged = estimates[estimate_cols].merge(
        leg_cols, on=["presenter", "affiliation"], how="left"
    )
    attendees: list[dict[str, Any]] = []
    seen: set[str] = set()
    from src.registry.key_resolution import get_registry_key_resolver
    from src.sources.delegates import canonical_person_name, delegate_person_key

    resolver = get_registry_key_resolver()
    columns = list(merged.columns)
    presenter_idx = columns.index("presenter")
    affiliation_idx = columns.index("affiliation")
    co2e_idx = columns.index("co2e_kg")
    origin_country_idx = (
        columns.index("origin_country") if "origin_country" in columns else None
    )
    for row in merged.itertuples(index=False, name=None):
        name = "" if pd.isna(row[presenter_idx]) else str(row[presenter_idx]).strip()
        affiliation = _clean_affiliation_value(row[affiliation_idx])
        if not name:
            continue
        key = _emissions_location_key(affiliation)
        location_id = key_to_id.get(key)
        if not location_id:
            continue
        display_name = canonical_person_name(name)
        person_key = delegate_person_key(name, affiliation=affiliation)
        if person_key.startswith("icrs-p-"):
            display_name = resolver.canonical_name(person_key, fallback=display_name)
        display_affiliation = affiliation_display_name(affiliation) or affiliation
        identity_key = (
            person_key.casefold()
            if person_key.startswith("icrs-p-")
            else f"{display_name.casefold()}|{display_affiliation.casefold()}"
        )
        if identity_key in seen:
            continue
        seen.add(identity_key)
        origin_country = ""
        if origin_country_idx is not None and pd.notna(row[origin_country_idx]):
            origin_country = str(row[origin_country_idx]).strip().upper()
        cluster_id = (
            country_to_cluster.get(origin_country, "") if origin_country else ""
        )
        attendees.append(
            {
                "id": _stable_attendee_id(
                    display_name,
                    location_id,
                    person_key=person_key,
                    affiliation=display_affiliation,
                ),
                "name": display_name,
                "person_key": person_key,
                "affiliation": display_affiliation,
                "location_id": location_id,
                "co2e_kg": round(float(row[co2e_idx]), 1),
                "origin_country": origin_country,
                "country_cluster_id": cluster_id,
            }
        )
    attendees.sort(key=lambda item: item["name"].casefold())
    return attendees


def _build_pool_payload(
    estimates: pd.DataFrame, summary: dict[str, Any], legs: pd.DataFrame
) -> dict[str, Any]:
    """Build a speaker/delegate pool; country clusters are added later by enrichment."""
    if not summary.get("context"):
        summary = {
            **summary,
            "context": _build_emissions_context(estimates, float(summary["co2e_kg"])),
        }
    location_rows, key_to_id = _build_emissions_locations(estimates, legs)
    attendee_rows = _build_emissions_attendees(
        estimates, legs, key_to_id, country_to_cluster={}
    )
    rankings = sorted(location_rows, key=lambda row: row["co2e_kg"], reverse=True)
    return {
        "meta": {
            "headline": {
                "co2e_kg": round(summary["co2e_kg"], 1),
                "co2e_low_kg": round(summary["co2e_low_kg"], 1),
                "co2e_high_kg": round(summary["co2e_high_kg"], 1),
                "co2e_tonnes": round(summary["co2e_tonnes"], 2),
                "attendees_estimated": summary["attendees_estimated"],
                "attendees_missing_location": summary["attendees_missing_location"],
                "attendee_label": summary.get("attendee_label", "speakers"),
                "unique_routes_queried": summary.get("unique_routes_queried", 0),
                "api_queries_used": summary.get("api_queries_used", 0),
            },
            "assumptions": summary.get("assumptions", {}),
            "uncertainty": summary.get("uncertainty", {}),
            "by_transport_mode": summary.get("by_transport_mode", []),
            "context": summary.get("context", {}),
        },
        "locations": location_rows,
        "attendees": attendee_rows,
        "rankings": rankings[:30],
        "by_country": summary.get("by_country", [])[:30],
        "country_clusters": [],
        "country_to_cluster": {},
    }


def export_emissions_site_data(
    estimates: pd.DataFrame,
    summary: dict[str, Any],
    *,
    legs: pd.DataFrame | None = None,
    all_delegates: tuple[pd.DataFrame, dict[str, Any], pd.DataFrame] | None = None,
    delegate_meta: dict[str, Any] | None = None,
    save_path: str | Path = DEFAULT_EMISSIONS_SITE_PATH,
    show_progress: bool = False,
) -> Path:
    """Export travel emissions for the static emissions tab."""
    from datetime import UTC, datetime

    from src.site.export_progress import run_with_progress

    if legs is None:
        legs = estimates[["presenter", "affiliation"]].copy()
        legs["latitude"] = pd.NA
        legs["longitude"] = pd.NA
    speakers_pool = _build_pool_payload(estimates, summary, legs)
    from src.registry.check_in_attendance import load_privacy_restricted_person_keys
    from src.site.map_exclusions import filter_emissions_pool

    privacy_keys = load_privacy_restricted_person_keys()
    speakers_pool = filter_emissions_pool(speakers_pool)
    if delegate_meta and delegate_meta.get("checked_in_speaker_count"):
        speaker_headline = speakers_pool["meta"].get("headline", {})
        checked_in_speakers = int(delegate_meta["checked_in_speaker_count"])
        speaker_headline["attendees_with_travel_estimates"] = speaker_headline.get(
            "attendees_estimated"
        )
        speaker_headline["checked_in_count"] = checked_in_speakers
        speakers_pool["meta"]["headline"] = speaker_headline
    payload: dict[str, Any] = {
        "meta": {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "delegate_meta": delegate_meta or {},
            "offset_choropleth": {
                **OFFSET_CHOROPLETH_META,
                "boundaries_path": COUNTRY_BOUNDARIES_REL,
                "min_cluster_size": 3,
            },
        },
        "speakers": speakers_pool,
    }
    if all_delegates is not None:
        delegate_estimates, delegate_summary, delegate_legs = all_delegates
        full_delegate_pool = _build_pool_payload(
            delegate_estimates, delegate_summary, delegate_legs
        )
        payload["all_delegates"] = filter_emissions_pool(
            full_delegate_pool,
            privacy_person_keys=privacy_keys,
            preserve_headline=True,
        )
        if delegate_meta and delegate_meta.get("checked_in_count"):
            delegate_headline = payload["all_delegates"]["meta"].get("headline", {})
            checked_in = int(delegate_meta["checked_in_count"])
            delegate_headline["attendees_with_travel_estimates"] = delegate_headline.get(
                "attendees_estimated"
            )
            delegate_headline["attendees_estimated"] = checked_in
            delegate_headline["checked_in_count"] = checked_in
            payload["all_delegates"]["meta"]["headline"] = delegate_headline
    else:
        payload["all_delegates"] = speakers_pool
    from src.emissions.emissions_site_enrichment import enrich_emissions_payload

    payload = enrich_emissions_payload(payload)
    from src.site.map_exclusions import (
        export_emissions_excluded_backend_json,
        export_emissions_excluded_js,
    )

    export_emissions_excluded_js()
    export_emissions_excluded_backend_json()
    output_path = Path(save_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    def _write_export() -> None:
        js_body = f"/** Generated by estimate_travel_emissions.py – do not edit by hand. */\nexport const EMISSIONS_DATA = {json.dumps(payload, ensure_ascii=False, indent=2)};\n"
        output_path.write_text(js_body, encoding="utf-8")

    if show_progress:
        run_with_progress("Serialising and writing emissions-data.js", _write_export)
    else:
        _write_export()
    return output_path
