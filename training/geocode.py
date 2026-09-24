"""Reverse-geocode session start points to a city and département.

France is served by the BAN (Base Adresse Nationale), which is free, keyless and
returns the département directly in its `context` field. It covers only France,
so anything it does not recognise falls back to Nominatim.

Results are cached as Place rows keyed on coordinates rounded to ~110 m, so the
trailheads and front doors a training log revisits cost one lookup each.
"""

from __future__ import annotations

import logging
import time

import sqlite3

import requests

from .models import Place, add_place, place_at

BAN_URL = "https://api-adresse.data.gouv.fr/reverse/"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
USER_AGENT = "training-record/0.1 (personal training log)"

# Nominatim's usage policy allows at most one request per second.
NOMINATIM_MIN_INTERVAL = 1.1
_last_nominatim_call = 0.0

logger = logging.getLogger(__name__)


def _parse_ban_context(context: str) -> tuple[str, str, str]:
    """"15, Cantal, Auvergne-Rhône-Alpes" -> ("15", "Cantal", "Auvergne-Rhône-Alpes")."""
    parts = [p.strip() for p in (context or "").split(",")]
    parts += [""] * (3 - len(parts))
    return parts[0], parts[1], parts[2]


def _lookup_ban(latitude: float, longitude: float) -> dict | None:
    response = requests.get(
        BAN_URL,
        params={"lat": latitude, "lon": longitude},
        headers={"User-Agent": USER_AGENT},
        timeout=20,
    )
    response.raise_for_status()
    features = response.json().get("features") or []
    if not features:
        return None
    props = features[0].get("properties", {})
    code, departement, region = _parse_ban_context(props.get("context", ""))
    return {
        "city": props.get("city", ""),
        "postcode": props.get("postcode", ""),
        "departement": departement,
        "departement_code": code,
        "region": region,
        "country_code": "FR",
        "label": props.get("label", ""),
        "source": "ban",
    }


def _lookup_nominatim(latitude: float, longitude: float) -> dict | None:
    global _last_nominatim_call
    wait = NOMINATIM_MIN_INTERVAL - (time.monotonic() - _last_nominatim_call)
    if wait > 0:
        time.sleep(wait)
    _last_nominatim_call = time.monotonic()

    response = requests.get(
        NOMINATIM_URL,
        params={"lat": latitude, "lon": longitude, "format": "jsonv2", "zoom": 12},
        headers={"User-Agent": USER_AGENT},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    address = payload.get("address") or {}
    if not address:
        return None
    city = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
        or address.get("hamlet")
        or ""
    )
    return {
        "city": city,
        "postcode": address.get("postcode", ""),
        "departement": address.get("county", ""),
        "departement_code": "",
        "region": address.get("state", ""),
        "country_code": (address.get("country_code") or "").upper()[:2],
        "label": payload.get("display_name", ""),
        "source": "nominatim",
    }


def resolve_place(conn: sqlite3.Connection, latitude: float, longitude: float) -> Place | None:
    """Place for these coordinates, from cache when possible. None if lookup fails."""
    lat, lon = Place.round_coords(latitude, longitude)
    existing = place_at(conn, lat, lon)
    if existing is not None:
        return existing

    fields = None
    for lookup in (_lookup_ban, _lookup_nominatim):
        try:
            fields = lookup(lat, lon)
        except requests.RequestException as exc:
            logger.warning("%s failed for %s,%s: %s", lookup.__name__, lat, lon, exc)
            continue
        if fields:
            break

    if not fields:
        logger.warning("no reverse-geocoding result for %s,%s", lat, lon)
        return None

    place = add_place(conn, Place(latitude=lat, longitude=lon, **fields))
    logger.info("geocoded %s,%s -> %s (%s)", lat, lon, place, fields["source"])
    return place
