"""
Location for home tuition: GPS / searched pin → city, locality, PIN.

All Google calls happen HERE with the server key (settings.GOOGLE_MAPS_API_KEY),
so the apps never hold a Google key and can't fake a city:
  - reverse_geocode(lat, lng)  Geocoding API
  - search_places(query)       Places API (New) autocomplete, India only
  - place_location(place_id)   Places API (New) place details → lat/lng

City names are normalised through the admin "City Merge" table (city_aliases),
e.g. "Secunderabad" → "Hyderabad", so matching is a plain equality check.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Optional

import httpx
from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models.home_tuition import CityAlias

log = logging.getLogger(__name__)

_GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
_AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
_PLACE_URL = "https://places.googleapis.com/v1/places/{place_id}"


@dataclass
class ResolvedLocation:
    latitude: float
    longitude: float
    city: str
    locality: Optional[str]
    pin_code: Optional[str]
    formatted_address: Optional[str]   # shown only to the person who pinned it

    def as_dict(self) -> dict:
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "city": self.city,
            "locality": self.locality,
            "pin_code": self.pin_code,
            "formatted_address": self.formatted_address,
        }


def _require_key() -> str:
    if not settings.GOOGLE_MAPS_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Location service is not set up yet. Please try again later.",
        )
    return settings.GOOGLE_MAPS_API_KEY


def _unavailable(exc: Exception | None = None) -> HTTPException:
    if exc:
        log.warning("Google Maps call failed: %s", exc)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Couldn't find your location right now. Please try again.",
    )


def validate_coordinates(lat: float, lng: float) -> None:
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0):
        raise HTTPException(status_code=400, detail="Invalid location. Please pick your location again.")


def normalise_city(db: Session, city: Optional[str]) -> Optional[str]:
    """Apply admin City Merge. Returns the canonical display name."""
    name = (city or "").strip()
    if not name:
        return None
    alias = db.query(CityAlias).filter(CityAlias.alias == name.lower()).first()
    return alias.city if alias else name


def same_city(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a and b and a.strip().lower() == b.strip().lower())


def city_filter(column, city: str):
    """SQLAlchemy filter: case-insensitive city equality."""
    return func.lower(column) == city.strip().lower()


def _component(components: list[dict], *types: str, key: str = "long_name") -> Optional[str]:
    for wanted in types:
        for comp in components:
            if wanted in comp.get("types", []):
                value = comp.get(key)
                if value:
                    return value
    return None


def reverse_geocode(db: Session, lat: float, lng: float) -> ResolvedLocation:
    """lat/lng → city / locality / PIN using the Geocoding API."""
    validate_coordinates(lat, lng)
    key = _require_key()
    try:
        with httpx.Client(timeout=10) as client:
            res = client.get(_GEOCODE_URL, params={
                "latlng": f"{lat},{lng}",
                "key": key,
                "language": "en",
                "region": "in",
            })
        data = res.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise _unavailable(exc)

    if data.get("status") != "OK" or not data.get("results"):
        if data.get("status") not in ("ZERO_RESULTS",):
            log.warning("Geocoding status %s: %s", data.get("status"), data.get("error_message"))
            raise _unavailable()
        raise HTTPException(status_code=400, detail="We couldn't recognise this place. Please pick a nearby spot.")

    results = data["results"]
    # Use the most detailed result for locality/PIN, but look across results for the city.
    first = results[0]
    comps = first.get("address_components", [])
    all_comps = [c for r in results for c in r.get("address_components", [])]

    city = (
        _component(comps, "locality")
        or _component(all_comps, "locality")
        or _component(all_comps, "administrative_area_level_3")
        or _component(all_comps, "administrative_area_level_2")
    )
    if not city:
        raise HTTPException(status_code=400, detail="We couldn't find a city for this location. Please pick a nearby spot.")

    locality = (
        _component(comps, "sublocality_level_1", "sublocality", "neighborhood")
        or _component(all_comps, "sublocality_level_1", "sublocality", "neighborhood")
    )
    pin = _component(comps, "postal_code") or _component(all_comps, "postal_code")

    return ResolvedLocation(
        latitude=round(lat, 6),
        longitude=round(lng, 6),
        city=normalise_city(db, city),
        locality=locality,
        pin_code=pin,
        formatted_address=first.get("formatted_address"),
    )


def search_places(query: str) -> list[dict]:
    """Area search box (India only). Returns [{place_id, title, subtitle}]."""
    q = (query or "").strip()
    if len(q) < 2:
        return []
    key = _require_key()
    try:
        with httpx.Client(timeout=10) as client:
            res = client.post(
                _AUTOCOMPLETE_URL,
                headers={"X-Goog-Api-Key": key, "Content-Type": "application/json"},
                json={"input": q[:100], "includedRegionCodes": ["in"], "languageCode": "en"},
            )
        data = res.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise _unavailable(exc)
    if res.status_code != 200:
        log.warning("Places autocomplete %s: %s", res.status_code, str(data)[:300])
        raise _unavailable()

    out = []
    for s in data.get("suggestions", []):
        p = s.get("placePrediction")
        if not p or not p.get("placeId"):
            continue
        fmt = p.get("structuredFormat") or {}
        out.append({
            "place_id": p["placeId"],
            "title": (fmt.get("mainText") or {}).get("text") or (p.get("text") or {}).get("text"),
            "subtitle": (fmt.get("secondaryText") or {}).get("text"),
        })
    return out[:8]


def place_location(place_id: str) -> tuple[float, float]:
    """Place id (from search_places) → (lat, lng)."""
    pid = (place_id or "").strip()
    if not pid or "/" in pid or len(pid) > 300:
        raise HTTPException(status_code=400, detail="Invalid place")
    key = _require_key()
    try:
        with httpx.Client(timeout=10) as client:
            res = client.get(
                _PLACE_URL.format(place_id=pid),
                headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": "location"},
            )
        data = res.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise _unavailable(exc)
    loc = data.get("location") if res.status_code == 200 else None
    if not loc:
        log.warning("Place details %s: %s", res.status_code, str(data)[:300])
        raise _unavailable()
    return float(loc["latitude"]), float(loc["longitude"])


def distance_km(lat1, lng1, lat2, lng2) -> Optional[float]:
    """Straight-line (haversine) distance in km, 1 decimal. None if any is missing."""
    if None in (lat1, lng1, lat2, lng2):
        return None
    lat1, lng1, lat2, lng2 = map(float, (lat1, lng1, lat2, lng2))
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.asin(math.sqrt(a)), 1)
