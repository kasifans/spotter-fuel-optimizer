from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers

from optimizer.services.routing_service import (
    RoutingServiceError,
    geocode_us_location,
    get_driving_route,
)
from optimizer.services.fuel_optimizer import optimize_fuel_stops


@api_view(["GET"])
def health_check(request):
    """Health check endpoint for Spotter Fuel Route Optimizer."""
    return Response(
        {
            "status": "success",
            "service": "Spotter Fuel Route Optimizer",
            "message": "API is running successfully",
            "version": "1.0.0",
        },
        status=status.HTTP_200_OK,
    )


class RouteRequestSerializer(serializers.Serializer):
    start_location = serializers.CharField(max_length=255)
    destination_location = serializers.CharField(max_length=255)
    max_range_miles = serializers.FloatField(default=500, min_value=1, max_value=2000)
    mpg = serializers.FloatField(default=10, min_value=0.1, max_value=100)
    corridor_miles = serializers.FloatField(default=20, min_value=0, max_value=100)


@extend_schema(
    request=RouteRequestSerializer,
    responses={
        200: OpenApiResponse(description="Route and fuel-stop optimization result."),
        400: OpenApiResponse(description="Invalid request."),
        422: OpenApiResponse(description="Route could not be optimized with verified stations."),
        502: OpenApiResponse(description="Geocoding or routing provider error."),
    },
    description=(
        "Builds a US driving route and selects cost-effective fuel stops from "
        "verified stations in the imported dataset. Assumes a full tank at departure."
    ),
)
@api_view(["POST"])
def optimize_route(request):
    serializer = RouteRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    values = serializer.validated_data

    try:
        start = geocode_us_location(values["start_location"])
        destination = geocode_us_location(values["destination_location"])
        route = get_driving_route(start, destination)

        distance_miles = route["distance_m"] / 1609.344
        duration_hours = route["duration_s"] / 3600

        optimization = optimize_fuel_stops(
            route_geometry=route["geometry"],
            route_distance_miles=distance_miles,
            max_range_miles=values["max_range_miles"],
            mpg=values["mpg"],
            corridor_miles=values["corridor_miles"],
        )
    except RoutingServiceError as exc:
        return Response(
            {"status": "error", "message": str(exc)},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    except (ValueError, RuntimeError) as exc:
        return Response(
            {"status": "error", "message": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    response_data = {
        "status": "success" if optimization["feasible"] else "route_not_fully_optimizable",
        "origin": {
            "input": values["start_location"],
            "formatted": start.formatted,
            "latitude": start.latitude,
            "longitude": start.longitude,
        },
        "destination": {
            "input": values["destination_location"],
            "formatted": destination.formatted,
            "latitude": destination.latitude,
            "longitude": destination.longitude,
        },
        "route": {
            "provider": route["provider"],
            "distance_miles": round(distance_miles, 2),
            "duration_hours": round(duration_hours, 2),
            "geometry": route["geometry"],
        },
        "vehicle": {
            "max_range_miles": values["max_range_miles"],
            "fuel_economy_mpg": values["mpg"],
            "assumed_starting_fuel": "full tank",
        },
        "optimization": optimization,
        "limitations": [
            "Only VERIFIED stations with coordinates are considered.",
            "Stations within the configured corridor are ranked by their projected position on the route; road detours are not individually routed.",
            "Conflicting price observations are excluded because the source dataset has no timestamp or fuel-grade field.",
            "OSRM public demo availability and usage limits are outside this application's control.",
        ],
    }

    response_status = (
        status.HTTP_200_OK if optimization["feasible"]
        else status.HTTP_422_UNPROCESSABLE_ENTITY
    )
    return Response(response_data, status=response_status)
