
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from typing import Any

from pyproj import Transformer
from shapely.geometry import LineString, Point
from shapely.ops import transform

from optimizer.models import FuelStation


METERS_PER_MILE = 1609.344
DEFAULT_MAX_RANGE_MILES = 500.0
DEFAULT_MPG = 10.0
DEFAULT_CORRIDOR_MILES = 20.0

_TO_PROJECTED = Transformer.from_crs(
    "EPSG:4326",
    "EPSG:5070",
    always_xy=True,
).transform


@dataclass
class RouteCandidate:
    station: FuelStation
    along_route_miles: float
    off_route_miles: float
    price: float


@dataclass
class FuelLabel:
    cost: float
    remaining_range: float
    previous_node: int | None
    previous_label: int | None
    purchase_at_previous_gallons: float


def _unique_station_price(
    station: FuelStation,
) -> tuple[float | None, bool]:
    """Use a station price only when all observations agree."""

    values = {
        Decimal(str(price.retail_price))
        for price in station.prices.all()
    }

    if not values:
        return None, False

    if len(values) != 1:
        return None, True

    return float(next(iter(values))), False


def _load_route_candidates(
    route_geometry: dict[str, Any],
    route_distance_miles: float,
    corridor_miles: float,
) -> tuple[list[RouteCandidate], int, int]:

    coordinates = route_geometry.get("coordinates") or []

    if len(coordinates) < 2:
        raise ValueError(
            "Route geometry contains fewer than two coordinates."
        )

    route_line = LineString(
        [(float(lon), float(lat)) for lon, lat in coordinates]
    )

    if (
        route_line.is_empty
        or not route_line.is_valid
        or route_line.length == 0
    ):
        raise ValueError("Route geometry is invalid.")

    projected_line = transform(_TO_PROJECTED, route_line)
    projected_length = projected_line.length

    if projected_length <= 0:
        raise ValueError("Could not calculate projected route length.")

    stations = (
        FuelStation.objects
        .filter(
            geocoding_status=FuelStation.GeocodingStatus.VERIFIED,
            latitude__isnull=False,
            longitude__isnull=False,
        )
        .prefetch_related("prices")
    )

    candidates: list[RouteCandidate] = []
    ambiguous_price_count = 0
    verified_station_count = stations.count()

    for station in stations:

        price, ambiguous = _unique_station_price(station)

        if ambiguous:
            ambiguous_price_count += 1
            continue

        if price is None or price <= 0:
            continue

        point = Point(
            float(station.longitude),
            float(station.latitude),
        )

        projected_point = transform(_TO_PROJECTED, point)

        off_route_miles = (
            projected_line.distance(projected_point) / METERS_PER_MILE
        )

        if off_route_miles > corridor_miles:
            continue

        projected_along_m = projected_line.project(projected_point)

        fraction = max(
            0.0,
            min(1.0, projected_along_m / projected_length),
        )

        along_route_miles = fraction * route_distance_miles

        # Origin and destination are not fuel stops.
        if not 0 < along_route_miles < route_distance_miles:
            continue

        candidates.append(
            RouteCandidate(
                station=station,
                along_route_miles=along_route_miles,
                off_route_miles=off_route_miles,
                price=price,
            )
        )

    candidates.sort(
        key=lambda item: (
            item.along_route_miles,
            item.station.opis_id,
        )
    )

    return candidates, verified_station_count, ambiguous_price_count


def _prune_labels(labels: list[FuelLabel]) -> list[FuelLabel]:
    """
    Keep non-dominated states.

    A state is dominated when another state has:
    - Equal or lower accumulated cost.
    - Equal or greater remaining driving range.
    """

    retained: list[FuelLabel] = []

    for label in sorted(
        labels,
        key=lambda item: (item.cost, -item.remaining_range),
    ):

        dominated = any(
            other.cost <= label.cost
            and other.remaining_range >= label.remaining_range
            for other in retained
        )

        if not dominated:
            retained.append(label)

    return retained


def optimize_fuel_stops(
    route_geometry: dict[str, Any],
    route_distance_miles: float,
    max_range_miles: float = DEFAULT_MAX_RANGE_MILES,
    mpg: float = DEFAULT_MPG,
    corridor_miles: float = DEFAULT_CORRIDOR_MILES,
) -> dict[str, Any]:
    """
    Find a minimum-cost sequence of fuel stops along a fixed route.

    Assumptions:
    - Vehicle starts with a full tank.
    - Initial fuel expenditure is excluded.
    - At a selected station, buy only enough fuel to reach the next node.
    - Remaining fuel carries over between legs.
    - Only verified stations with unambiguous prices are eligible.

    Bulk purchases for future legs are not modeled.
    """

    parameters = (
        route_distance_miles,
        max_range_miles,
        mpg,
        corridor_miles,
    )

    if not all(isfinite(value) for value in parameters):
        raise ValueError("All distance and vehicle parameters must be finite.")

    if route_distance_miles <= 0:
        raise ValueError("Route distance must be positive.")

    if max_range_miles <= 0 or mpg <= 0 or corridor_miles < 0:
        raise ValueError(
            "Range and MPG must be positive; corridor cannot be negative."
        )

    (
        candidates,
        verified_count,
        ambiguous_count,
    ) = _load_route_candidates(
        route_geometry,
        route_distance_miles,
        corridor_miles,
    )

    nodes: list[dict[str, Any]] = [
        {
            "kind": "origin",
            "distance": 0.0,
            "candidate": None,
        }
    ]

    for candidate in candidates:
        nodes.append(
            {
                "kind": "station",
                "distance": candidate.along_route_miles,
                "candidate": candidate,
            }
        )

    nodes.append(
        {
            "kind": "destination",
            "distance": route_distance_miles,
            "candidate": None,
        }
    )

    # Each route node may have multiple non-dominated fuel states.
    labels: list[list[FuelLabel]] = [[] for _ in nodes]

    # The vehicle starts with a full tank.
    labels[0].append(
        FuelLabel(
            cost=0.0,
            remaining_range=max_range_miles,
            previous_node=None,
            previous_label=None,
            purchase_at_previous_gallons=0.0,
        )
    )

    for j in range(1, len(nodes)):

        current_distance = nodes[j]["distance"]
        possible_labels: list[FuelLabel] = []

        for i in range(j):

            leg_miles = current_distance - nodes[i]["distance"]

            if leg_miles < 0 or leg_miles > max_range_miles:
                continue

            for label_index, previous_label in enumerate(labels[i]):

                # Fuel already in the tank when arriving at this node.
                available_range = previous_label.remaining_range

                # A selected station can sell enough fuel to refill
                # the tank up to its maximum capacity.
                purchase_gallons = 0.0
                added_cost = 0.0

                if nodes[i]["kind"] == "station":

                    departure_station: RouteCandidate = (
                        nodes[i]["candidate"]
                    )

                    purchase_miles = max(
                        0.0,
                        leg_miles - available_range,
                    )

                    purchase_gallons = purchase_miles / mpg

                    added_cost = (
                        purchase_gallons * departure_station.price
                    )

                elif leg_miles > available_range:
                    # The origin starts full and cannot refuel
                    # before reaching the first station.
                    continue

                # The purchase is only large enough to complete this leg.
                # Therefore unused fuel is carried forward.
                remaining_range = max(
                    0.0,
                    available_range + purchase_gallons * mpg - leg_miles,
                )

                possible_labels.append(
                    FuelLabel(
                        cost=previous_label.cost + added_cost,
                        remaining_range=remaining_range,
                        previous_node=i,
                        previous_label=label_index,
                        purchase_at_previous_gallons=purchase_gallons,
                    )
                )

        labels[j] = _prune_labels(possible_labels)

    destination_index = len(nodes) - 1

    if not labels[destination_index]:

        return {
            "feasible": False,
            "reason": (
                "No feasible sequence of verified, unambiguous-price "
                "stations can cover this route within the vehicle's "
                "maximum range."
            ),
            "max_range_miles": max_range_miles,
            "mpg": mpg,
            "corridor_miles": corridor_miles,
            "verified_station_count": verified_count,
            "eligible_route_station_count": len(candidates),
            "stations_excluded_for_conflicting_prices": ambiguous_count,
            "stops": [],
            "estimated_fuel_cost_usd": None,
        }

    # Select the cheapest state at the destination.
    best_label_index = min(
        range(len(labels[destination_index])),
        key=lambda index: labels[destination_index][index].cost,
    )

    # Reconstruct the selected transitions.
    transitions: list[tuple[int, int, float]] = []

    cursor_node = destination_index
    cursor_label = best_label_index

    while cursor_node != 0:

        current_label = labels[cursor_node][cursor_label]
        previous_node = current_label.previous_node
        previous_label = current_label.previous_label

        if previous_node is None or previous_label is None:
            raise RuntimeError(
                "Fuel-stop optimizer could not reconstruct its route."
            )

        transitions.append(
            (
                previous_node,
                cursor_node,
                current_label.purchase_at_previous_gallons,
            )
        )

        cursor_node = previous_node
        cursor_label = previous_label

    transitions.reverse()

    selected_stops = []

    for from_node, to_node, purchase_gallons in transitions:

        if nodes[from_node]["kind"] != "station":
            continue

        # Do not report a stop when no fuel was purchased.
        if purchase_gallons <= 1e-9:
            continue

        candidate: RouteCandidate = nodes[from_node]["candidate"]

        selected_stops.append(
            {
                "opis_id": candidate.station.opis_id,
                "name": candidate.station.name,
                "address": candidate.station.address,
                "city": candidate.station.city,
                "state": candidate.station.state,
                "latitude": float(candidate.station.latitude),
                "longitude": float(candidate.station.longitude),
                "route_position_miles": round(
                    candidate.along_route_miles,
                    2,
                ),
                "distance_from_route_miles": round(
                    candidate.off_route_miles,
                    2,
                ),
                "price_per_gallon_usd": round(candidate.price, 4),
                "estimated_gallons_purchased": round(
                    purchase_gallons,
                    3,
                ),
                "estimated_purchase_cost_usd": round(
                    purchase_gallons * candidate.price,
                    2,
                ),
            }
        )

    best_cost = labels[destination_index][best_label_index].cost

    return {
        "feasible": True,
        "max_range_miles": max_range_miles,
        "mpg": mpg,
        "corridor_miles": corridor_miles,
        "verified_station_count": verified_count,
        "eligible_route_station_count": len(candidates),
        "stations_excluded_for_conflicting_prices": ambiguous_count,
        "stops": selected_stops,
        "estimated_fuel_cost_usd": round(best_cost, 2),
        "fuel_consumed_gallons_estimate": round(
            route_distance_miles / mpg,
            3,
        ),
        "initial_tank_assumption": (
            "Full tank at trip start; initial fuel cost excluded."
        ),
        "price_method": (
            "A station is eligible only when all imported price "
            "observations for that station have the same value. "
            "Conflicting observations are excluded because the source "
            "dataset has no timestamp or fuel-grade field."
        ),
        "purchase_method": (
            "Fuel is purchased only when required to reach the next "
            "selected node. Remaining fuel carries over between legs. "
            "Bulk purchases for future legs are not modeled."
        ),
    }
