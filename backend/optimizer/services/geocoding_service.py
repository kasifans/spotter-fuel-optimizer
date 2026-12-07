
import hashlib
import json
from html import unescape
from html.parser import HTMLParser
import math
import re
import threading
import time
import xml.etree.ElementTree as ET

from decimal import Decimal
from difflib import SequenceMatcher

import requests

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from urllib.parse import urlparse

from pyproj import Transformer
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import transform


# ============================================================
# API CONFIGURATION
# ============================================================

GEOAPIFY_PLACES_URL = "https://api.geoapify.com/v2/places"
GEOAPIFY_GEOCODE_URL = "https://api.geoapify.com/v1/geocode/search"
OSM_API_URL = "https://api.openstreetmap.org/api/0.6"
OVERPASS_API_URL = "https://overpass-api.de/api/interpreter"
# Use a second public Overpass instance only when the primary is unavailable.
# A query syntax error (HTTP 400) is not retried against another endpoint.
OVERPASS_FALLBACK_URLS = (
    "https://overpass.kumi.systems/api/interpreter",
)
OVERPASS_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
OVERPASS_REQUEST_TIMEOUT = 55

REQUEST_TIMEOUT = 25

INITIAL_SEARCH_RADIUS = 20000
EXPANDED_SEARCH_RADIUS = 50000

NAME_MATCH_THRESHOLD = 0.80

AMBIGUITY_DISTANCE_METERS = 250
AMBIGUITY_SCORE_GAP = 0.08

# Nearby OSM features can represent different mapped parts of one site.
NEARBY_FEATURE_CORROBORATION_METERS = 150
# City-centre distance is a ranking signal, not proof of station identity.
CITY_DISTANCE_AMBIGUITY_GAP_METERS = 10000

# Persistent cache expiration periods.
CITY_CACHE_TIMEOUT = 30 * 24 * 60 * 60          # 30 days
PLACES_CACHE_TIMEOUT = 7 * 24 * 60 * 60        # 7 days
OSM_GEOMETRY_CACHE_TIMEOUT = 30 * 24 * 60 * 60 # 30 days
HIGHWAY_GEOMETRY_CACHE_TIMEOUT = 14 * 24 * 60 * 60
HIGHWAY_SEARCH_RADIUS_METERS = 10000
HIGHWAY_MATCH_THRESHOLD_METERS = 250

# Conservative client-side request intervals. These can be overridden
# in Django settings without changing this service.
GEOAPIFY_MIN_REQUEST_INTERVAL = getattr(
    settings,
    "GEOAPIFY_MIN_REQUEST_INTERVAL",
    0.5,
)
OSM_MIN_REQUEST_INTERVAL = getattr(
    settings,
    "OSM_MIN_REQUEST_INTERVAL",
    1.0,
)

_REQUEST_THROTTLE_LOCK = threading.Lock()
_LAST_REQUEST_TIME = {}


def build_cache_key(prefix, payload):
    """Build a deterministic cache key without including API credentials."""

    serialized = json.dumps(
        payload,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return f"geocoding:{prefix}:{digest}"

ROAD_PATTERNS = [
    r"\bus[- ]?\d+\b",
    r"\bi[- ]?\d+\b",
    r"\bsr[- ]?\d+\b",
    r"\bhighway[- ]?\d+\b",
    r"\broute[- ]?\d+\b",
    r"\bstate[- ]?highway[- ]?\d+\b",
]

NAME_STOPWORDS = {
    "the",
    "of",
    "at",
    "and",
    "inc",
    "llc",
    "company",
    "co",
    "corporation",
}


# ============================================================
# EXCEPTIONS
# ============================================================

class GeocodingServiceError(Exception):
    """Raised when a station cannot be reliably geocoded."""


# ============================================================
# TEXT NORMALIZATION AND MATCHING
# ============================================================

def normalize_text(value):
    """Normalize text for comparison."""

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value or "").lower(),
    )


def name_similarity(station_name, candidate_name):
    """
    Compare station and candidate names.

    Handles compound names and allows a business name to appear
    inside a longer station name.
    """

    station = normalize_text(station_name)
    candidate = normalize_text(candidate_name)

    if not station or not candidate:
        return 0.0

    if station == candidate:
        return 1.0

    station_words = [
        word
        for word in re.findall(
            r"[a-z0-9]+",
            str(station_name).lower(),
        )
        if word not in NAME_STOPWORDS
    ]

    candidate_words = [
        word
        for word in re.findall(
            r"[a-z0-9]+",
            str(candidate_name).lower(),
        )
        if word not in NAME_STOPWORDS
    ]

    station_compact = "".join(station_words)
    candidate_compact = "".join(candidate_words)

    if station_compact == candidate_compact:
        return 1.0

    if min(
        len(station_compact),
        len(candidate_compact),
    ) >= 5:

        if (
            station_compact in candidate_compact
            or candidate_compact in station_compact
        ):
            return 0.90

    return SequenceMatcher(
        None,
        station_compact,
        candidate_compact,
    ).ratio()


def extract_store_number(value):
    """Extract a store number from names such as KWIK TRIP #796."""

    match = re.search(
        r"(?:#\s*|store\s*|no\.?\s*)(\d+)\b",
        str(value or ""),
        re.IGNORECASE,
    )

    return match.group(1) if match else None


def clean_brand_query(station_name):
    """Remove store numbers and generic facility descriptions."""

    value = str(station_name or "")

    value = re.sub(
        r"#\s*\d+\b",
        "",
        value,
        flags=re.IGNORECASE,
    )

    value = re.sub(
        r"\b\d+\b",
        "",
        value,
    )

    generic_terms = (
        r"\b(truck\s+stop|travel\s+center|"
        r"stopping\s+center|truck\s+center)\b"
    )

    value = re.sub(
        generic_terms,
        " ",
        value,
        flags=re.IGNORECASE,
    )

    value = re.sub(
        r"[^a-zA-Z0-9 ]",
        " ",
        value,
    )

    return " ".join(value.split()).strip()


def extract_road_references(address):
    """Extract highway identifiers from an address."""

    references = set()

    for pattern in ROAD_PATTERNS:
        matches = re.findall(
            pattern,
            str(address or "").lower(),
        )

        for match in matches:
            references.add(normalize_text(match))

    return references


def canonical_road_reference(value):
    """Normalize common US highway reference formats to a stable identifier."""
    text = str(value or "").lower().strip()
    text = re.sub(r"\binterstate\s*", "i", text)
    text = re.sub(r"\bu\.?s\.?\s*(?:highway|route)?\s*", "us", text)
    text = re.sub(r"\bstate\s+(?:highway|route)\s*", "sr", text)
    text = re.sub(r"\bhighway\s*", "", text)
    text = re.sub(r"\broute\s*", "", text)
    compact = normalize_text(text)
    compact = re.sub(r"^statehighway", "sr", compact)
    compact = re.sub(r"^stateroute", "sr", compact)
    match = re.fullmatch(r"(i|us|sr)(\d+)", compact)
    return f"{match.group(1)}{match.group(2)}" if match else compact


def road_reference_query_pattern(references):
    """Build a conservative Overpass regex for the station's road references."""
    alternatives = []
    for reference in sorted(references):
        canonical = canonical_road_reference(reference)
        match = re.fullmatch(r"(i|us|sr)(\d+)", canonical)
        if not match:
            continue
        prefix, number = match.groups()
        if prefix == "i":
            alternatives.extend([rf"I[ .-]?{number}", rf"Interstate[ .-]?{number}"])
        elif prefix == "us":
            alternatives.extend([rf"US[ .-]?{number}", rf"U\.?S\.?[ .-]?{number}"])
        else:
            alternatives.extend([
                rf"SR[ .-]?{number}",
                rf"State[ .-]?(Route|Highway)[ .-]?{number}",
            ])
    return "|".join(dict.fromkeys(alternatives))


def address_has_matching_road(
    station_address,
    candidate_address,
):
    """Check whether two addresses share a highway identifier."""

    station_roads = extract_road_references(
        station_address
    )

    candidate_roads = extract_road_references(
        candidate_address
    )

    return bool(
        station_roads.intersection(candidate_roads)
    )


def candidate_identity_score(station, candidate):
    """
    Compare a station against available OSM identity fields.

    An exact store reference is strong business identity evidence.
    It does not independently establish highway location.
    """

    raw = candidate.get("raw", {})

    station_number = extract_store_number(
        station.name
    )

    candidate_reference = str(
        raw.get("ref")
        or extract_store_number(candidate.get("name"))
        or ""
    ).strip()

    reference_match = bool(
        station_number
        and candidate_reference
        and station_number == candidate_reference
    )

    identity_values = [
        candidate.get("name"),
        raw.get("brand"),
        raw.get("operator"),
        raw.get("alt_name"),
        raw.get("name:en"),
    ]

    scores = [
        name_similarity(station.name, value)
        for value in identity_values
        if value
    ]

    best_score = max(scores, default=0.0)

    return {
        "identity_score": best_score,
        "reference_match": reference_match,
        "station_number": station_number,
        "candidate_reference": candidate_reference or None,
    }


# ============================================================
# GEOGRAPHIC UTILITIES
# ============================================================

def haversine_distance(
    lat1,
    lon1,
    lat2,
    lon2,
):
    """Calculate the distance between two coordinates in metres."""

    earth_radius = 6371000

    lat1 = math.radians(lat1)
    lon1 = math.radians(lon1)

    lat2 = math.radians(lat2)
    lon2 = math.radians(lon2)

    delta_lat = lat2 - lat1
    delta_lon = lon2 - lon1

    value = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(delta_lon / 2) ** 2
    )

    return (
        2
        * earth_radius
        * math.asin(
            math.sqrt(min(1.0, value))
        )
    )


# ============================================================
# FUEL STATION GEOCODER
# ============================================================

class FuelStationGeocoder:
    """Geocode fuel stations using Geoapify and OpenStreetMap."""

    def __init__(self):

        self.api_key = settings.GEOAPIFY_API_KEY

        if not self.api_key:
            raise GeocodingServiceError(
                "GEOAPIFY_API_KEY is not configured."
            )

        self.session = requests.Session()

        self.session.headers.update({
            "User-Agent": "SpotterFuelRouteOptimizer/1.1"
        })

        retry_strategy = Retry(
            total=3,
            connect=3,
            read=2,
            status=3,
            backoff_factor=1,
            status_forcelist=[
                429,
                500,
                502,
                503,
                504,
            ],
            allowed_methods=["GET"],
            respect_retry_after_header=True,
        )

        adapter = HTTPAdapter(
            max_retries=retry_strategy,
            pool_connections=5,
            pool_maxsize=5,
        )

        self.session.mount(
            "https://",
            adapter,
        )

        self.session.mount(
            "http://",
            adapter,
        )

    def _request_get(self, url, **kwargs):
        """Send a GET request with separate per-provider throttling."""

        host = urlparse(url).netloc.lower()

        if "geoapify.com" in host:
            minimum_interval = GEOAPIFY_MIN_REQUEST_INTERVAL
        elif "openstreetmap.org" in host:
            minimum_interval = OSM_MIN_REQUEST_INTERVAL
        else:
            minimum_interval = 0.0

        if minimum_interval > 0:
            with _REQUEST_THROTTLE_LOCK:
                now = time.monotonic()
                previous = _LAST_REQUEST_TIME.get(host, 0.0)
                elapsed = now - previous

                if elapsed < minimum_interval:
                    time.sleep(minimum_interval - elapsed)

                _LAST_REQUEST_TIME[host] = time.monotonic()

        return self.session.get(url, **kwargs)

    def _request_post(self, url, **kwargs):
        """Send a throttled POST request for Overpass queries."""
        host = urlparse(url).netloc.lower()
        minimum_interval = OSM_MIN_REQUEST_INTERVAL if "openstreetmap.org" in host or "overpass" in host else 0.0
        if minimum_interval > 0:
            with _REQUEST_THROTTLE_LOCK:
                now = time.monotonic()
                previous = _LAST_REQUEST_TIME.get(host, 0.0)
                elapsed = now - previous
                if elapsed < minimum_interval:
                    time.sleep(minimum_interval - elapsed)
                _LAST_REQUEST_TIME[host] = time.monotonic()
        return self.session.post(url, **kwargs)

    # ========================================================
    # CITY GEOCODING
    # ========================================================

    def _get_city_coordinates(self, station):
        """Resolve and persistently cache the station's city coordinates."""

        query = f"{station.city}, {station.state}, USA"

        cache_key = build_cache_key(
            "city",
            {
                "query": query,
                "country": "us",
                "result_type": "city",
            },
        )

        cached_coordinates = cache.get(cache_key)
        if cached_coordinates is not None:
            return tuple(cached_coordinates)

        response = self._request_get(
            GEOAPIFY_GEOCODE_URL,
            params={
                "text": query,
                "format": "json",
                "limit": 5,
                "filter": "countrycode:us",
                "apiKey": self.api_key,
            },
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()

        results = response.json().get("results", [])
        city_results = [
            result
            for result in results
            if result.get("result_type") == "city"
        ]

        if not city_results:
            raise GeocodingServiceError(
                f"Could not resolve city reference: {query}"
            )

        result = city_results[0]
        coordinates = (
            float(result["lat"]),
            float(result["lon"]),
        )

        cache.set(
            cache_key,
            coordinates,
            CITY_CACHE_TIMEOUT,
        )
        return coordinates

    # ========================================================
    # GEOAPIFY PLACES SEARCH
    # ========================================================

    def _search_fuel_places(
        self,
        latitude,
        longitude,
        radius=None,
        name=None,
    ):
        """Search and persistently cache Geoapify fuel-place results."""

        # The API key is intentionally excluded from the cache key.
        params = {
            "categories": "service.vehicle.fuel",
            "bias": f"proximity:{longitude},{latitude}",
            "limit": 100,
        }

        if radius is not None:
            params["filter"] = (
                f"circle:{longitude},{latitude},{radius}"
            )

        if name:
            params["name"] = name

        cache_key = build_cache_key("places", params)
        cached_features = cache.get(cache_key)
        if cached_features is not None:
            return cached_features

        request_params = {
            **params,
            "apiKey": self.api_key,
        }

        response = self._request_get(
            GEOAPIFY_PLACES_URL,
            params=request_params,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()

        features = response.json().get("features", [])

        # Only successful responses are cached. Empty successful results
        # are valid and are cached to avoid repeating identical searches.
        cache.set(
            cache_key,
            features,
            PLACES_CACHE_TIMEOUT,
        )
        return features

    # ========================================================
    # OSM DATA NORMALIZATION
    # ========================================================

    @staticmethod
    def _normalize_osm_type(osm_type):
        """Convert Geoapify OSM abbreviations into full names."""

        mapping = {
            "n": "node",
            "w": "way",
            "r": "relation",
            "node": "node",
            "way": "way",
            "relation": "relation",
        }

        return mapping.get(osm_type)

    @staticmethod
    def _state_matches(
        station_state,
        candidate_address,
        properties,
    ):
        """Check whether the candidate belongs to the expected state."""

        datasource = properties.get(
            "datasource",
            {},
        )

        raw = datasource.get(
            "raw",
            {},
        )

        candidate_state = (
            properties.get("state_code")
            or properties.get("state")
            or raw.get("state")
            or ""
        )

        if candidate_state:
            if normalize_text(
                candidate_state
            ) == normalize_text(station_state):
                return True

        pattern = (
            r"(?:^|[, ])"
            + re.escape(station_state.upper())
            + r"(?:[, ]|$)"
        )

        return bool(
            re.search(
                pattern,
                str(candidate_address or "").upper(),
            )
        )

    @staticmethod
    def _extract_candidate(feature):
        """
        Extract candidate data while preserving original OSM tags.

        HGV access has three possible values:
            True  = explicitly allowed
            False = explicitly denied
            None  = not specified
        """

        properties = feature.get(
            "properties",
            {},
        )

        datasource = properties.get(
            "datasource",
            {},
        )

        raw = datasource.get(
            "raw",
            {},
        )

        hgv_value = str(
            raw.get("hgv", "")
        ).strip().lower()

        if hgv_value == "yes":
            hgv_access = True
        elif hgv_value == "no":
            hgv_access = False
        else:
            hgv_access = None

        return {
            "name": (
                properties.get("name")
                or raw.get("name")
            ),

            "address": properties.get(
                "formatted",
                "",
            ),

            "latitude": properties.get("lat"),
            "longitude": properties.get("lon"),

            "osm_type": raw.get("osm_type"),
            "osm_id": raw.get("osm_id"),

            "amenity": raw.get("amenity"),

            "hgv": hgv_access,

            "raw": raw,
            "properties": properties,
            "discovery_sources": [],
        }

    # ========================================================
    # CANDIDATE COLLECTION
    # ========================================================

    def _collect_candidates(
        self,
        station,
        latitude,
        longitude,
    ):
        """Collect fuel candidates, expanding discovery when identity is weak."""

        unique = {}

        def add_features(features, source):
            for feature in features:
                candidate = self._extract_candidate(feature)
                osm_type = candidate.get("osm_type")
                osm_id = candidate.get("osm_id")

                if not osm_type or not osm_id:
                    continue

                key = (str(osm_type), str(osm_id))
                candidate["discovery_sources"] = [source]

                if key in unique:
                    existing = unique[key]
                    sources = set(existing.get("discovery_sources", []))
                    sources.add(source)
                    existing["discovery_sources"] = sorted(sources)

                    if len(candidate.get("raw", {})) > len(existing.get("raw", {})):
                        candidate["discovery_sources"] = sorted(sources)
                        unique[key] = candidate
                else:
                    unique[key] = candidate

        # First pass: nearby fuel facilities.
        features = self._search_fuel_places(
            latitude,
            longitude,
            radius=INITIAL_SEARCH_RADIUS,
        )
        add_features(features, "initial_geographic")

        # Second pass: targeted brand search.
        brand_query = clean_brand_query(station.name)
        if brand_query:
            features = self._search_fuel_places(
                latitude,
                longitude,
                name=brand_query,
            )
            add_features(features, "brand_search")

        # Expand geographic discovery if no credible, non-conflicting
        # identity candidate has been found in the first two searches.
        credible_identity_found = False
        station_number = extract_store_number(station.name)

        for candidate in unique.values():
            if candidate.get("amenity") != "fuel" or not candidate.get("name"):
                continue

            identity = candidate_identity_score(station, candidate)
            candidate_reference = identity.get("candidate_reference")
            reference_conflict = bool(
                station_number
                and candidate_reference
                and station_number != candidate_reference
            )

            state_match = self._state_matches(
                station.state,
                candidate.get("address", ""),
                candidate.get("properties", {}),
            )

            if (
                state_match
                and not reference_conflict
                and (
                    identity.get("reference_match")
                    or identity.get("identity_score", 0.0) >= NAME_MATCH_THRESHOLD
                )
            ):
                credible_identity_found = True
                break

        if not credible_identity_found:
            features = self._search_fuel_places(
                latitude,
                longitude,
                radius=EXPANDED_SEARCH_RADIUS,
            )
            add_features(features, "expanded_geographic")

        return list(unique.values())

    # ========================================================
    # OPENSTREETMAP GEOMETRY
    # ========================================================

    def _get_osm_geometry(self, osm_type, osm_id):
        """Retrieve OSM geometry from persistent cache when available."""

        normalized_type = self._normalize_osm_type(osm_type)
        if normalized_type is None:
            raise GeocodingServiceError(
                "Unknown OpenStreetMap geometry type."
            )

        cache_key = build_cache_key(
            "osm_geometry",
            {
                "osm_type": normalized_type,
                "osm_id": str(osm_id),
            },
        )

        cached_geometry = cache.get(cache_key)
        if cached_geometry is not None:
            return tuple(cached_geometry)

        geometry = self._fetch_osm_geometry(
            normalized_type,
            osm_id,
        )

        cache.set(
            cache_key,
            geometry,
            OSM_GEOMETRY_CACHE_TIMEOUT,
        )
        return geometry

    def _fetch_osm_geometry(
        self,
        osm_type,
        osm_id,
    ):
        """
        Retrieve OSM geometry.

        Node:
            Return its latitude and longitude.

        Closed way:
            Calculate its projected polygon centroid.
        """

        osm_type = self._normalize_osm_type(
            osm_type
        )

        if osm_type is None:
            raise GeocodingServiceError(
                "Unknown OpenStreetMap geometry type."
            )

        # Node geometry
        if osm_type == "node":

            url = f"{OSM_API_URL}/node/{osm_id}"

            response = self._request_get(
                url,
                timeout=REQUEST_TIMEOUT,
            )

            response.raise_for_status()

            root = ET.fromstring(
                response.content
            )

            node = root.find("node")

            if node is None:
                raise GeocodingServiceError(
                    "OpenStreetMap node not found."
                )

            return (
                float(node.attrib["lat"]),
                float(node.attrib["lon"]),
            )

        # Way geometry
        if osm_type != "way":
            raise GeocodingServiceError(
                "Relation geometry requires separate handling."
            )

        url = f"{OSM_API_URL}/way/{osm_id}/full"

        response = self._request_get(
            url,
            timeout=REQUEST_TIMEOUT,
        )

        response.raise_for_status()

        root = ET.fromstring(
            response.content
        )

        nodes = {
            node.attrib["id"]: (
                float(node.attrib["lon"]),
                float(node.attrib["lat"]),
            )
            for node in root.findall("node")
        }

        way = root.find("way")

        if way is None:
            raise GeocodingServiceError(
                "OpenStreetMap way not found."
            )

        coordinates = []

        for reference in way.findall("nd"):

            node_id = reference.attrib["ref"]

            if node_id not in nodes:
                raise GeocodingServiceError(
                    f"OSM geometry is missing node {node_id}."
                )

            coordinates.append(
                nodes[node_id]
            )

        if len(coordinates) < 4:
            raise GeocodingServiceError(
                "OSM way does not contain enough polygon points."
            )

        if coordinates[0] != coordinates[-1]:
            raise GeocodingServiceError(
                "OSM way is not a closed polygon."
            )

        polygon = Polygon(coordinates)

        if not polygon.is_valid or polygon.is_empty:
            raise GeocodingServiceError(
                "OSM polygon geometry is invalid."
            )

        forward = Transformer.from_crs(
            "EPSG:4326",
            "EPSG:5070",
            always_xy=True,
        ).transform

        backward = Transformer.from_crs(
            "EPSG:5070",
            "EPSG:4326",
            always_xy=True,
        ).transform

        projected_polygon = transform(
            forward,
            polygon,
        )

        projected_centroid = (
            projected_polygon.centroid
        )

        centroid = transform(
            backward,
            projected_centroid,
        )

        return (
            float(centroid.y),
            float(centroid.x),
        )

    # ========================================================
    # CANDIDATE-LEVEL DIAGNOSTICS
    # ========================================================

    def _diagnose_candidates(
        self,
        station,
        candidates,
        anchor_latitude,
        anchor_longitude,
        evaluated_candidates=None,
    ):
        """Return an auditable explanation for every discovered OSM candidate.

        This method is diagnostic only. It does not relax or change the
        automatic verification rules used by _evaluate_candidates().
        """

        diagnostics = []
        evaluated_by_id = {}

        for evaluated_candidate in evaluated_candidates or []:
            key = (
                str(evaluated_candidate.get("osm_type")),
                str(evaluated_candidate.get("osm_id")),
            )
            evaluated_by_id[key] = evaluated_candidate

        for candidate in candidates:
            reasons = []
            identity = candidate_identity_score(station, candidate)
            identity_score = identity["identity_score"]
            state_match = self._state_matches(
                station.state,
                candidate.get("address", ""),
                candidate.get("properties", {}),
            )

            latitude = candidate.get("latitude")
            longitude = candidate.get("longitude")
            distance = None
            if latitude is not None and longitude is not None:
                try:
                    distance = round(
                        haversine_distance(
                            anchor_latitude,
                            anchor_longitude,
                            float(latitude),
                            float(longitude),
                        ),
                        1,
                    )
                except (TypeError, ValueError):
                    reasons.append("invalid_coordinates")

            if candidate.get("amenity") != "fuel":
                reasons.append("not_tagged_as_fuel")
            if not candidate.get("name"):
                reasons.append("missing_business_name")
            if latitude is None or longitude is None:
                reasons.append("missing_coordinates")
            if not state_match:
                reasons.append("state_mismatch")

            station_number = identity.get("station_number")
            candidate_reference = identity.get("candidate_reference")
            reference_conflict = bool(
                station_number
                and candidate_reference
                and station_number != candidate_reference
            )
            if reference_conflict:
                reasons.append("store_reference_conflict")

            identity_pass = bool(
                identity.get("reference_match")
                or identity_score >= NAME_MATCH_THRESHOLD
            )
            if not identity_pass:
                reasons.append("identity_below_threshold")

            if distance is not None and distance > EXPANDED_SEARCH_RADIUS:
                reasons.append("outside_maximum_search_distance")

            road_match = address_has_matching_road(
                station.address,
                candidate.get("address", ""),
            )
            if not road_match:
                reasons.append("no_matching_highway_in_formatted_address")
            highway_info = evaluated_by_id.get(
                (str(candidate.get("osm_type")), str(candidate.get("osm_id"))),
                {},
            ).get("highway_proximity")
            if highway_info:
                query_status = highway_info.get("query_status")
                if query_status == "success" and not highway_info.get("highway_match"):
                    reasons.append("matching_osm_highway_not_within_250m")
                elif query_status in {"request_failed", "invalid_response"}:
                    reasons.append(f"osm_highway_query_{query_status}")
                elif query_status == "skipped_no_parseable_road_reference":
                    reasons.append("no_parseable_source_highway_reference")
            elif not highway_info:
                reasons.append("no_osm_highway_geometry_evidence")

            structurally_eligible = (
                candidate.get("amenity") == "fuel"
                and bool(candidate.get("name"))
                and latitude is not None
                and longitude is not None
                and state_match
                and not reference_conflict
                and identity_pass
                and distance is not None
                and distance <= EXPANDED_SEARCH_RADIUS
            )

            evaluated = evaluated_by_id.get(
                (str(candidate.get("osm_type")), str(candidate.get("osm_id"))),
                {},
            )

            if structurally_eligible and evaluated.get("nearby_feature_corroboration"):
                disposition = "eligible_with_nearby_feature_corroboration"
            elif structurally_eligible and evaluated.get("highway_geometry_match"):
                disposition = "eligible_with_osm_highway_geometry_match"
            elif structurally_eligible and road_match:
                disposition = "eligible_for_existing_verification_checks"
            elif structurally_eligible:
                disposition = "identity_match_but_location_evidence_missing"
            else:
                disposition = "rejected_by_existing_candidate_checks"

            raw = candidate.get("raw", {}) or {}
            selected_tags = {
                key: raw.get(key)
                for key in (
                    "name", "brand", "operator", "ref", "alt_name",
                    "name:en", "amenity", "hgv", "addr:street",
                    "addr:housenumber", "addr:city", "addr:state",
                    "addr:postcode", "highway", "access", "motor_vehicle",
                )
                if raw.get(key) is not None
            }

            diagnostics.append({
                "disposition": disposition,
                "rejection_reasons": reasons,
                "candidate_name": candidate.get("name"),
                "candidate_address": candidate.get("address"),
                "candidate_latitude": latitude,
                "candidate_longitude": longitude,
                "candidate_street": raw.get("addr:street"),
                "candidate_house_number": raw.get("addr:housenumber"),
                "identity_score": round(identity_score, 3),
                "reference_match": identity.get("reference_match"),
                "station_number": station_number,
                "candidate_reference": candidate_reference,
                "state_match": state_match,
                "road_match": road_match,
                "location_evidence": evaluated.get("location_evidence", road_match),
                "nearby_feature_corroboration": evaluated.get("nearby_feature_corroboration", False),
                "corroborating_osm_ids": evaluated.get("corroborating_osm_ids", []),
                "distance_to_corroborating_feature_m": evaluated.get("distance_to_corroborating_feature_m"),
                "highway_geometry_match": evaluated.get("highway_geometry_match", False),
                "highway_proximity": evaluated.get("highway_proximity"),
                "highway_search_status": evaluated.get("highway_search_status"),
                "highway_search_radius_m": evaluated.get("highway_search_radius_m"),
                "highway_match_threshold_m": evaluated.get("highway_match_threshold_m"),
                "highway_elements_returned": evaluated.get("highway_elements_returned"),
                "highway_matching_way_count": evaluated.get("highway_matching_way_count"),
                "highway_matched_road_refs": evaluated.get("highway_matched_road_refs", []),
                "highway_closest_distance_m": evaluated.get("highway_closest_distance_m"),
                "highway_error": evaluated.get("highway_error"),
                "highway_endpoint_used": evaluated.get("highway_endpoint_used"),
                "highway_attempted_endpoints": evaluated.get("highway_attempted_endpoints", []),
                "highway_http_status": evaluated.get("highway_http_status"),
                "distance_from_city_m": distance,
                "hgv_access": candidate.get("hgv"),
                "osm_type": self._normalize_osm_type(candidate.get("osm_type")),
                "osm_id": str(candidate.get("osm_id")) if candidate.get("osm_id") is not None else None,
                "discovery_sources": candidate.get("discovery_sources", []),
                "osm_tags": selected_tags,
            })

        return diagnostics

    # ========================================================
    # HIGHWAY GEOMETRY VALIDATION (V5.3)
    # ========================================================

    def _get_highway_proximity_evidence(self, station, candidates):
        """
        Validate source-road references against OSM highway geometry.

        The 10 km radius is discovery-only. A highway match is accepted as
        location evidence only within HIGHWAY_MATCH_THRESHOLD_METERS.

        The primary Overpass endpoint is attempted first. Fallback endpoints are
        tried for transient failures and invalid/non-JSON responses. HTTP 400
        query errors are not retried. Response diagnostics are bounded and
        recorded for manual investigation. Successful responses are cached;
        failures are not.
        """
        station_roads = {
            canonical_road_reference(item)
            for item in extract_road_references(station.address)
        }
        pattern = road_reference_query_pattern(station_roads)

        targets = []
        for candidate in candidates:
            if candidate.get("road_match"):
                continue
            lat, lon = candidate.get("latitude"), candidate.get("longitude")
            if lat is None or lon is None:
                continue
            targets.append({
                "osm_type": str(candidate.get("osm_type")),
                "osm_id": str(candidate.get("osm_id")),
                "lat": round(float(lat), 5),
                "lon": round(float(lon), 5),
            })

        if not targets:
            return {}

        def diagnostic(status, **extra):
            base = {
                "query_status": status,
                "search_radius_m": HIGHWAY_SEARCH_RADIUS_METERS,
                "match_threshold_m": HIGHWAY_MATCH_THRESHOLD_METERS,
                "query_road_refs": sorted(station_roads),
                "target_count": len(targets),
                "elements_returned": 0,
                "matching_highway_way_count": 0,
                "matched_road_refs": [],
                "closest_distance_m": None,
                "highway_match": False,
                "endpoint_used": None,
                "attempted_endpoints": [],
                "http_status": None,
                "response_content_type": None,
                "response_snippet": None,
                "endpoint_diagnostics": [],
                "error": None,
            }
            base.update(extra)
            return {
                f'{target["osm_type"]}|{target["osm_id"]}': dict(base)
                for target in targets
            }

        if not pattern:
            return diagnostic("skipped_no_parseable_road_reference")

        cache_payload = {
            "roads": sorted(station_roads),
            "targets": sorted(
                targets,
                key=lambda item: (item["osm_type"], item["osm_id"]),
            ),
            "radius": HIGHWAY_SEARCH_RADIUS_METERS,
            "match_threshold": HIGHWAY_MATCH_THRESHOLD_METERS,
            "version": "v5_4",
        }
        cache_key = build_cache_key("highway_geometry_v5_4", cache_payload)
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        clauses = []
        for target in targets:
            clauses.append(
                f'way(around:{HIGHWAY_SEARCH_RADIUS_METERS},'
                f'{target["lat"]},{target["lon"]})'
                f'["highway"]["ref"~"{pattern}",i];'
            )

        query = (
            '[out:json][timeout:45];('
            + "".join(clauses)
            + ');out tags geom;'
        )

        endpoints = (OVERPASS_API_URL,) + tuple(OVERPASS_FALLBACK_URLS)
        attempted_endpoints = []
        endpoint_diagnostics = []
        elements = None
        endpoint_used = None
        last_error = None
        last_status_code = None
        last_content_type = None
        last_response_snippet = None

        class _ResponseTextExtractor(HTMLParser):
            """Extract readable text from HTML/XML provider error pages."""

            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.parts = []

            def handle_data(self, data):
                value = data.strip()
                if value:
                    self.parts.append(value)

        def bounded_response_snippet(response_obj):
            """Return a bounded, useful excerpt from JSON, HTML, or XML errors."""
            if response_obj is None:
                return None
            try:
                body = response_obj.text or ""
            except Exception:
                return None
            if not body.strip():
                return None

            content_type = str(
                response_obj.headers.get("Content-Type", "")
            ).lower()
            readable = body
            if "html" in content_type or "xml" in content_type or body.lstrip().startswith("<"):
                try:
                    parser = _ResponseTextExtractor()
                    parser.feed(body)
                    extracted = " ".join(parser.parts)
                    if extracted:
                        readable = unescape(extracted)
                except Exception:
                    # Preserve raw response text if markup parsing fails.
                    readable = body

            readable = re.sub(r"\s+", " ", readable).strip()
            if len(readable) <= 400:
                return readable

            # Keep both the beginning (provider/title) and the end (often the
            # actual Overpass remark/error) while keeping CSV fields compact.
            return readable[:180] + " ... " + readable[-215:]

        for endpoint_index, endpoint in enumerate(endpoints):
            attempted_endpoints.append(endpoint)
            response = None
            try:
                response = self._request_post(
                    endpoint,
                    data={"data": query},
                    headers={"Accept": "application/json"},
                    timeout=OVERPASS_REQUEST_TIMEOUT,
                )
                last_status_code = response.status_code
                last_content_type = response.headers.get("Content-Type", "")
                last_response_snippet = bounded_response_snippet(response)
                response.raise_for_status()

                try:
                    payload = response.json()
                except (ValueError, json.JSONDecodeError) as exc:
                    last_error = f"Invalid JSON response: {str(exc)}"[:300]
                    endpoint_diagnostics.append({
                        "endpoint": endpoint,
                        "http_status": response.status_code,
                        "content_type": last_content_type,
                        "error": last_error,
                        "response_snippet": last_response_snippet,
                    })
                    # A non-JSON response can be a proxy/gateway/interstitial
                    # page. Try the next configured endpoint, if available.
                    if endpoint_index < len(endpoints) - 1:
                        time.sleep(1.0)
                        continue
                    break

                if not isinstance(payload, dict):
                    last_error = "Overpass JSON response was not an object."
                    endpoint_diagnostics.append({
                        "endpoint": endpoint,
                        "http_status": response.status_code,
                        "content_type": last_content_type,
                        "error": last_error,
                        "response_snippet": last_response_snippet,
                    })
                    if endpoint_index < len(endpoints) - 1:
                        time.sleep(1.0)
                        continue
                    break

                elements = payload.get("elements", [])
                if not isinstance(elements, list):
                    last_error = "Overpass response 'elements' was not a list."
                    elements = None
                    endpoint_diagnostics.append({
                        "endpoint": endpoint,
                        "http_status": response.status_code,
                        "content_type": last_content_type,
                        "error": last_error,
                        "response_snippet": last_response_snippet,
                    })
                    if endpoint_index < len(endpoints) - 1:
                        time.sleep(1.0)
                        continue
                    break

                endpoint_used = endpoint
                endpoint_diagnostics.append({
                    "endpoint": endpoint,
                    "http_status": response.status_code,
                    "content_type": last_content_type,
                    "error": None,
                    "response_snippet": None,
                })
                break

            except requests.RequestException as exc:
                response_obj = getattr(exc, "response", None) or response
                last_status_code = getattr(response_obj, "status_code", None)
                last_content_type = (
                    response_obj.headers.get("Content-Type", "")
                    if response_obj is not None else None
                )
                last_response_snippet = bounded_response_snippet(response_obj)
                last_error = str(exc).replace("\n", " ")[:300]
                endpoint_diagnostics.append({
                    "endpoint": endpoint,
                    "http_status": last_status_code,
                    "content_type": last_content_type,
                    "error": last_error,
                    "response_snippet": last_response_snippet,
                })

                # Do not retry malformed queries (HTTP 400) or other
                # non-transient client errors. Retry only transport failures
                # and explicitly transient server/rate-limit responses.
                retryable = (
                    last_status_code is None
                    or last_status_code in OVERPASS_RETRYABLE_STATUS_CODES
                )
                if not retryable or endpoint_index == len(endpoints) - 1:
                    break
                time.sleep(1.0)

        if elements is None:
            status = (
                "invalid_response"
                if last_status_code == 200 or last_status_code is None
                else "request_failed"
            )
            return diagnostic(
                status,
                error=last_error,
                http_status=last_status_code,
                response_content_type=last_content_type,
                response_snippet=last_response_snippet,
                endpoint_diagnostics=endpoint_diagnostics,
                attempted_endpoints=attempted_endpoints,
            )

        if elements is None:
            status = (
                "request_failed"
                if last_status_code is not None or last_error
                else "invalid_response"
            )
            return diagnostic(
                status,
                error=last_error,
                http_status=last_status_code,
                attempted_endpoints=attempted_endpoints,
            )

        forward = Transformer.from_crs(
            "EPSG:4326", "EPSG:5070", always_xy=True
        ).transform

        highway_lines = []
        for element in elements:
            if element.get("type") != "way":
                continue
            tags = element.get("tags", {})
            ref_values = [
                canonical_road_reference(part)
                for part in str(tags.get("ref", "")).split(";")
            ]
            matching_refs = sorted(station_roads.intersection(ref_values))
            geometry = element.get("geometry", [])
            if not matching_refs or len(geometry) < 2:
                continue
            coordinates = [
                (float(point["lon"]), float(point["lat"]))
                for point in geometry
                if "lon" in point and "lat" in point
            ]
            if len(coordinates) < 2:
                continue
            line = LineString(coordinates)
            if line.is_empty or not line.is_valid:
                continue
            highway_lines.append({
                "line": transform(forward, line),
                "refs": matching_refs,
                "osm_id": str(element.get("id")),
            })

        evidence = {}
        for target in targets:
            point = transform(
                forward,
                Point(target["lon"], target["lat"]),
            )
            distances = []
            for highway in highway_lines:
                distance = point.distance(highway["line"])
                distances.append({
                    "distance_m": round(distance, 1),
                    "matched_road_refs": highway["refs"],
                    "highway_osm_id": highway["osm_id"],
                })

            distances.sort(key=lambda item: item["distance_m"])
            best = distances[0] if distances else None
            key = f'{target["osm_type"]}|{target["osm_id"]}'
            evidence[key] = {
                "query_status": "success",
                "search_radius_m": HIGHWAY_SEARCH_RADIUS_METERS,
                "match_threshold_m": HIGHWAY_MATCH_THRESHOLD_METERS,
                "query_road_refs": sorted(station_roads),
                "target_count": len(targets),
                "elements_returned": len(elements),
                "matching_highway_way_count": len(highway_lines),
                "matched_road_refs": best["matched_road_refs"] if best else [],
                "closest_distance_m": best["distance_m"] if best else None,
                "highway_osm_id": best["highway_osm_id"] if best else None,
                "distance_m": best["distance_m"] if best else None,
                "highway_match": bool(
                    best and best["distance_m"] <= HIGHWAY_MATCH_THRESHOLD_METERS
                ),
                "endpoint_used": endpoint_used,
                "attempted_endpoints": attempted_endpoints,
                "http_status": 200,
                "response_content_type": last_content_type,
                "response_snippet": None,
                "endpoint_diagnostics": endpoint_diagnostics,
                "error": None,
            }

        # Cache successful responses, including successful searches with
        # zero matching ways. Never cache transient provider failures.
        cache.set(cache_key, evidence, HIGHWAY_GEOMETRY_CACHE_TIMEOUT)
        return evidence

    # ========================================================
    # CANDIDATE EVALUATION
    # ========================================================

    def _evaluate_candidates(
        self,
        station,
        candidates,
        anchor_latitude,
        anchor_longitude,
    ):
        """
        Evaluate identity and location evidence independently.

        A nearby, same-brand fuel feature with a matching highway reference
        may corroborate an exact store-reference feature at the same site.
        Proximity to the city centre only ranks candidates; it never verifies
        a station by itself.
        """

        eligible = []

        for candidate in candidates:
            if candidate.get("amenity") != "fuel":
                continue
            if not candidate.get("name"):
                continue

            latitude = candidate.get("latitude")
            longitude = candidate.get("longitude")
            if latitude is None or longitude is None:
                continue

            identity = candidate_identity_score(station, candidate)
            identity_score = identity["identity_score"]
            reference_match = identity["reference_match"]
            station_number = identity["station_number"]
            candidate_reference = identity["candidate_reference"]

            state_match = self._state_matches(
                station.state,
                candidate.get("address", ""),
                candidate.get("properties", {}),
            )
            if not state_match:
                continue

            if (
                station_number
                and candidate_reference
                and station_number != candidate_reference
            ):
                continue

            if not reference_match and identity_score < NAME_MATCH_THRESHOLD:
                continue

            distance = haversine_distance(
                anchor_latitude,
                anchor_longitude,
                float(latitude),
                float(longitude),
            )
            if distance > EXPANDED_SEARCH_RADIUS:
                continue

            road_match = address_has_matching_road(
                station.address,
                candidate.get("address", ""),
            )

            eligible.append({
                **candidate,
                "name_similarity": identity_score,
                "identity_score": identity_score,
                "reference_match": reference_match,
                "station_number": station_number,
                "candidate_reference": candidate_reference,
                "road_match": road_match,
                "state_match": state_match,
                "distance_from_city_m": round(distance, 1),
                "location_evidence": road_match,
                "nearby_feature_corroboration": False,
                "corroborating_osm_ids": [],
                "distance_to_corroborating_feature_m": None,
            })

        # V5.2: validate source highway references against actual OSM road
        # geometry near identity-qualified candidates. This does not relax
        # the identity or conflicting-store-number checks above.
        highway_evidence = self._get_highway_proximity_evidence(station, eligible)
        for candidate in eligible:
            key = f'{candidate.get("osm_type")}|{candidate.get("osm_id")}'
            evidence = highway_evidence.get(key)
            candidate["highway_proximity"] = evidence
            if evidence:
                candidate["highway_search_status"] = evidence.get("query_status")
                candidate["highway_search_radius_m"] = evidence.get("search_radius_m")
                candidate["highway_match_threshold_m"] = evidence.get("match_threshold_m")
                candidate["highway_elements_returned"] = evidence.get("elements_returned")
                candidate["highway_matching_way_count"] = evidence.get("matching_highway_way_count")
                candidate["highway_matched_road_refs"] = evidence.get("matched_road_refs", [])
                candidate["highway_closest_distance_m"] = evidence.get("closest_distance_m")
                candidate["highway_error"] = evidence.get("error")
                candidate["highway_endpoint_used"] = evidence.get("endpoint_used")
                candidate["highway_attempted_endpoints"] = evidence.get("attempted_endpoints", [])
                candidate["highway_http_status"] = evidence.get("http_status")
                candidate["highway_response_content_type"] = evidence.get("response_content_type")
                candidate["highway_response_snippet"] = evidence.get("response_snippet")
                candidate["highway_endpoint_diagnostics"] = evidence.get("endpoint_diagnostics", [])
            else:
                candidate["highway_search_status"] = "not_queried"
                candidate["highway_search_radius_m"] = HIGHWAY_SEARCH_RADIUS_METERS
                candidate["highway_match_threshold_m"] = HIGHWAY_MATCH_THRESHOLD_METERS
                candidate["highway_elements_returned"] = None
                candidate["highway_matching_way_count"] = None
                candidate["highway_matched_road_refs"] = []
                candidate["highway_closest_distance_m"] = None
                candidate["highway_error"] = None
                candidate["highway_endpoint_used"] = None
                candidate["highway_attempted_endpoints"] = []
                candidate["highway_http_status"] = None
                candidate["highway_response_content_type"] = None
                candidate["highway_response_snippet"] = None
                candidate["highway_endpoint_diagnostics"] = []
            if evidence and evidence.get("highway_match"):
                candidate["location_evidence"] = True
                candidate["highway_geometry_match"] = True
            else:
                candidate["highway_geometry_match"] = False

        # Cross-feature corroboration: a separate, nearby OSM feature must
        # independently match the station identity, state and highway.
        for candidate in eligible:
            if candidate["road_match"]:
                continue

            corroborators = []
            for other in eligible:
                if other is candidate or not other["road_match"]:
                    continue

                separation = haversine_distance(
                    float(candidate["latitude"]),
                    float(candidate["longitude"]),
                    float(other["latitude"]),
                    float(other["longitude"]),
                )

                if separation > NEARBY_FEATURE_CORROBORATION_METERS:
                    continue

                # A conflicting store number was already excluded from
                # eligible candidates. Require a meaningful identity match
                # on both mapped features before treating them as one site.
                if (
                    candidate["identity_score"] >= NAME_MATCH_THRESHOLD
                    and other["identity_score"] >= NAME_MATCH_THRESHOLD
                ):
                    corroborators.append((separation, other))

            if corroborators:
                corroborators.sort(key=lambda item: item[0])
                candidate["location_evidence"] = True
                candidate["nearby_feature_corroboration"] = True
                candidate["corroborating_osm_ids"] = [
                    f'{item[1].get("osm_type")}/{item[1].get("osm_id")}'
                    for item in corroborators
                ]
                candidate["distance_to_corroborating_feature_m"] = round(
                    corroborators[0][0],
                    1,
                )

        # Rank by identity and independent location evidence first.
        # Distance from the city centre is only a tie-breaker.
        eligible.sort(
            key=lambda item: (
                item["reference_match"],
                item["location_evidence"],
                item["road_match"],
                item["identity_score"],
                item["hgv"] is True,
                -item["distance_from_city_m"],
            ),
            reverse=True,
        )

        return eligible

    # ========================================================
    # AMBIGUITY DETECTION
    # ========================================================

    def _has_competing_match(self, matches):
        """
        Flag similarly strong candidates only when their geographic context
        is also comparable. A distant same-brand location should not make a
        much closer candidate ambiguous merely because its name score is high.
        """

        if len(matches) < 2:
            return False

        best = matches[0]

        for other in matches[1:]:
            if best["reference_match"] != other["reference_match"]:
                continue
            if best["location_evidence"] != other["location_evidence"]:
                continue

            score_gap = best["identity_score"] - other["identity_score"]
            if score_gap > AMBIGUITY_SCORE_GAP:
                continue

            city_distance_gap = abs(
                best["distance_from_city_m"] - other["distance_from_city_m"]
            )
            if city_distance_gap > CITY_DISTANCE_AMBIGUITY_GAP_METERS:
                continue

            separation = haversine_distance(
                float(best["latitude"]),
                float(best["longitude"]),
                float(other["latitude"]),
                float(other["longitude"]),
            )

            if separation > AMBIGUITY_DISTANCE_METERS:
                return True

        return False

    # ========================================================
    # RESULT BUILDERS
    # ========================================================

    @staticmethod
    def _candidate_result(
        station,
        candidate,
        reason,
    ):
        """Build a diagnostic result for manual review."""

        return {
            "status": "REVIEW_REQUIRED",
            "station": station.opis_id,
            "reason": reason,

            "matched_name": candidate["name"],
            "matched_address": candidate["address"],

            "name_similarity": round(
                candidate["name_similarity"],
                3,
            ),

            "identity_score": round(
                candidate["identity_score"],
                3,
            ),

            "reference_match": candidate["reference_match"],

            "station_number": candidate["station_number"],
            "candidate_reference": candidate["candidate_reference"],

            "road_match": candidate["road_match"],
            "state_match": candidate["state_match"],
            "location_evidence": candidate["location_evidence"],
            "nearby_feature_corroboration": candidate["nearby_feature_corroboration"],
            "corroborating_osm_ids": candidate["corroborating_osm_ids"],
            "distance_to_corroborating_feature_m": candidate["distance_to_corroborating_feature_m"],
            "highway_geometry_match": candidate.get("highway_geometry_match", False),
            "highway_proximity": candidate.get("highway_proximity"),
            "highway_search_status": candidate.get("highway_search_status"),
            "highway_search_radius_m": candidate.get("highway_search_radius_m"),
            "highway_match_threshold_m": candidate.get("highway_match_threshold_m"),
            "highway_elements_returned": candidate.get("highway_elements_returned"),
            "highway_matching_way_count": candidate.get("highway_matching_way_count"),
            "highway_matched_road_refs": candidate.get("highway_matched_road_refs", []),
            "highway_closest_distance_m": candidate.get("highway_closest_distance_m"),
            "highway_error": candidate.get("highway_error"),
            "highway_endpoint_used": candidate.get("highway_endpoint_used"),
            "highway_attempted_endpoints": candidate.get("highway_attempted_endpoints", []),
            "highway_http_status": candidate.get("highway_http_status"),
            "highway_response_content_type": candidate.get("highway_response_content_type"),
            "highway_response_snippet": candidate.get("highway_response_snippet"),
            "highway_endpoint_diagnostics": candidate.get("highway_endpoint_diagnostics", []),

            "hgv_access": candidate["hgv"],

            "distance_from_city_m": (
                candidate["distance_from_city_m"]
            ),

            "osm_type": FuelStationGeocoder._normalize_osm_type(
                candidate["osm_type"]
            ),

            "osm_id": int(candidate["osm_id"]),

            "source": "OpenStreetMap",
        }

    # ========================================================
    # MAIN GEOCODING FUNCTION
    # ========================================================

    def geocode_station(
        self,
        station,
        dry_run=True,
    ):
        """
        Find and validate a fuel station.

        dry_run=True:
            Return the result without modifying the database.

        dry_run=False:
            Persist only candidates that pass all verification rules.

        Important:
            geocoding_confidence stores an identity score,
            not a statistically calibrated probability.
        """

        try:

            # Resolve city anchor
            anchor_lat, anchor_lon = (
                self._get_city_coordinates(station)
            )

            # Collect candidates
            candidates = self._collect_candidates(
                station,
                anchor_lat,
                anchor_lon,
            )

            # Evaluate candidates
            matches = self._evaluate_candidates(
                station,
                candidates,
                anchor_lat,
                anchor_lon,
            )

            candidate_diagnostics = self._diagnose_candidates(
                station,
                candidates,
                anchor_lat,
                anchor_lon,
                evaluated_candidates=matches,
            )

            if not matches:
                return {
                    "status": "REVIEW_REQUIRED",
                    "station": station.opis_id,
                    "reason": (
                        "No candidate satisfied the identity, "
                        "state and geographic validation checks."
                    ),
                    "candidate_count": len(candidates),
                    "eligible_match_count": 0,
                    "candidate_diagnostics": candidate_diagnostics,
                }

            # Ambiguity check
            if self._has_competing_match(matches):

                best = matches[0]

                result = self._candidate_result(
                    station,
                    best,
                    (
                        "Multiple similarly strong candidates "
                        "were found at different locations."
                    ),
                )

                result["candidate_count"] = len(matches)
                result["discovered_candidate_count"] = len(candidates)
                result["candidate_diagnostics"] = candidate_diagnostics

                return result

            best = matches[0]

            # Require independent highway/location evidence
            if not best["location_evidence"]:

                result = self._candidate_result(
                    station,
                    best,
                    (
                        "Business identity matched, but neither a matching formatted-address "
                        "road, nearby corroborating feature, nor matching OSM "
                        "highway geometry was found within the validation threshold."
                    ),
                )
                result["candidate_count"] = len(matches)
                result["discovered_candidate_count"] = len(candidates)
                result["candidate_diagnostics"] = candidate_diagnostics
                return result

            # Retrieve authoritative OSM geometry
            latitude, longitude = (
                self._get_osm_geometry(
                    best["osm_type"],
                    best["osm_id"],
                )
            )

            # Prepare verified result
            result = {
                "status": "VERIFIED",

                "station": station.opis_id,

                "matched_name": best["name"],
                "matched_address": best["address"],

                "name_similarity": round(
                    best["name_similarity"],
                    3,
                ),

                "identity_score": round(
                    best["identity_score"],
                    3,
                ),

                "reference_match": best["reference_match"],

                "station_number": best["station_number"],
                "candidate_reference": best["candidate_reference"],

                "road_match": best["road_match"],
                "state_match": best["state_match"],
                "location_evidence": best["location_evidence"],
                "nearby_feature_corroboration": best["nearby_feature_corroboration"],
                "corroborating_osm_ids": best["corroborating_osm_ids"],
                "distance_to_corroborating_feature_m": best["distance_to_corroborating_feature_m"],
                "highway_geometry_match": best.get("highway_geometry_match", False),
                "highway_proximity": best.get("highway_proximity"),
                "highway_search_status": best.get("highway_search_status"),
                "highway_search_radius_m": best.get("highway_search_radius_m"),
                "highway_match_threshold_m": best.get("highway_match_threshold_m"),
                "highway_elements_returned": best.get("highway_elements_returned"),
                "highway_matching_way_count": best.get("highway_matching_way_count"),
                "highway_matched_road_refs": best.get("highway_matched_road_refs", []),
                "highway_closest_distance_m": best.get("highway_closest_distance_m"),
                "highway_error": best.get("highway_error"),
                "highway_endpoint_used": best.get("highway_endpoint_used"),
                "highway_attempted_endpoints": best.get("highway_attempted_endpoints", []),
                "highway_http_status": best.get("highway_http_status"),
                "highway_response_content_type": best.get("highway_response_content_type"),
                "highway_response_snippet": best.get("highway_response_snippet"),
                "highway_endpoint_diagnostics": best.get("highway_endpoint_diagnostics", []),

                "hgv_access": best["hgv"],

                "distance_from_city_m": (
                    best["distance_from_city_m"]
                ),

                "latitude": round(
                    latitude,
                    6,
                ),

                "longitude": round(
                    longitude,
                    6,
                ),

                "osm_type": self._normalize_osm_type(
                    best["osm_type"]
                ),

                "osm_id": int(best["osm_id"]),

                "source": "OpenStreetMap",
                "candidate_count": len(matches),
                "discovered_candidate_count": len(candidates),
                "candidate_diagnostics": candidate_diagnostics,
            }

            # Database persistence
            if not dry_run:

                station.latitude = Decimal(
                    str(latitude)
                ).quantize(
                    Decimal("0.000001")
                )

                station.longitude = Decimal(
                    str(longitude)
                ).quantize(
                    Decimal("0.000001")
                )

                station.geocoding_status = (
                    station.GeocodingStatus.VERIFIED
                )

                station.geocoding_source = "OpenStreetMap"

                station.osm_type = (
                    self._normalize_osm_type(
                        best["osm_type"]
                    )
                )

                station.osm_id = int(
                    best["osm_id"]
                )

                station.geocoding_confidence = Decimal(
                    str(
                        round(
                            best["identity_score"],
                            3,
                        )
                    )
                )

                station.geocoded_at = timezone.now()

                station.save(
                    update_fields=[
                        "latitude",
                        "longitude",
                        "geocoding_status",
                        "geocoding_source",
                        "osm_type",
                        "osm_id",
                        "geocoding_confidence",
                        "geocoded_at",
                    ]
                )

            return result

        # External API errors
        except requests.RequestException as exc:

            return {
                "status": "FAILED",
                "station": station.opis_id,
                "reason": (
                    f"External API request failed: {exc}"
                ),
            }

        # Data and geometry errors
        except (
            ValueError,
            KeyError,
            TypeError,
            ET.ParseError,
            GeocodingServiceError,
        ) as exc:

            return {
                "status": "REVIEW_REQUIRED",
                "station": station.opis_id,
                "reason": str(exc),
            }
