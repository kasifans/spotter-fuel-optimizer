from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import requests
from django.conf import settings


GEOAPIFY_URL = "https://api.geoapify.com/v1/geocode/search"
OSRM_ROUTE_URL = "https://router.project-osrm.org/route/v1/driving"


class RoutingServiceError(Exception):
    """Raised when an address cannot be geocoded or a road route cannot be built."""


@dataclass(frozen=True)
class Coordinates:
    latitude: float
    longitude: float
    formatted: str


def geocode_us_location(location: str) -> Coordinates:
    api_key = getattr(settings, "GEOAPIFY_API_KEY", "")
    if not api_key:
        raise RoutingServiceError(
            "GEOAPIFY_API_KEY is missing. Check the project-root .env file."
        )

    try:
        response = requests.get(
            GEOAPIFY_URL,
            params={
                "text": location,
                "format": "json",
                "filter": "countrycode:us",
                "limit": 1,
                "apiKey": api_key,
            },
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        raise RoutingServiceError(f"Geoapify request failed: {exc}") from exc
    except ValueError as exc:
        raise RoutingServiceError("Geoapify returned invalid JSON.") from exc

    results = payload.get("results") or []
    if not results:
        raise RoutingServiceError(
            f"Could not find a US location for: {location}"
        )

    result = results[0]
    if result.get("country_code") not in ("us", "USA", None):
        raise RoutingServiceError("The selected location is not in the United States.")

    try:
        latitude = float(result["lat"])
        longitude = float(result["lon"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RoutingServiceError(
            f"Geoapify returned incomplete coordinates for: {location}"
        ) from exc

    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise RoutingServiceError("Geoapify returned out-of-range coordinates.")

    return Coordinates(
        latitude=latitude,
        longitude=longitude,
        formatted=result.get("formatted") or location,
    )


def get_driving_route(start: Coordinates, destination: Coordinates) -> dict[str, Any]:
    coordinate_path = (
        f"{start.longitude},{start.latitude};"
        f"{destination.longitude},{destination.latitude}"
    )
    url = f"{OSRM_ROUTE_URL}/{coordinate_path}"

    try:
        response = requests.get(
            url,
            params={
                "overview": "full",
                "geometries": "geojson",
                "steps": "false",
                "alternatives": "false",
            },
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        raise RoutingServiceError(f"OSRM routing request failed: {exc}") from exc
    except ValueError as exc:
        raise RoutingServiceError("OSRM returned invalid JSON.") from exc

    if payload.get("code") != "Ok" or not payload.get("routes"):
        message = payload.get("message") or payload.get("code") or "Unknown routing error"
        raise RoutingServiceError(f"OSRM could not build a route: {message}")

    route = payload["routes"][0]
    geometry = route.get("geometry")
    if not geometry or geometry.get("type") != "LineString":
        raise RoutingServiceError("OSRM did not return usable route geometry.")

    return {
        "geometry": geometry,
        "distance_m": float(route["distance"]),
        "duration_s": float(route["duration"]),
        "provider": "OSRM",
    }
