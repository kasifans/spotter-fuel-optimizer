
from django.test import TestCase

from optimizer.models import FuelStation, FuelPrice
from optimizer.services.fuel_optimizer import optimize_fuel_stops


class FuelOptimizerTests(TestCase):

    def setUp(self):
        self.station = self.create_station(
            opis_id=1001,
            name="Test Fuel Station",
            longitude=-95.0,
            price="3.0000",
        )

    def create_station(
        self,
        opis_id,
        name,
        longitude,
        price="3.0000",
    ):
        station = FuelStation.objects.create(
            opis_id=opis_id,
            name=name,
            address="US Highway 1",
            city="Test City",
            state="OK",
            rack_id=opis_id,
            latitude=36.0,
            longitude=longitude,
            geocoding_status=FuelStation.GeocodingStatus.VERIFIED,
        )

        FuelPrice.objects.create(
            station=station,
            retail_price=price,
        )

        return station

    def make_route(self, distance=600):
        return {
            "type": "LineString",
            "coordinates": [
                [-96.0, 36.0],
                [-90.0, 36.0],
            ],
        }

    def station_longitude(self, fraction):
        return -96.0 + (6.0 * fraction)

    def test_short_route_needs_no_stop(self):
        result = optimize_fuel_stops(
            route_geometry=self.make_route(100),
            route_distance_miles=100,
            max_range_miles=500,
            mpg=10,
            corridor_miles=20,
        )

        self.assertTrue(result["feasible"])
        self.assertEqual(result["stops"], [])
        self.assertEqual(
            result["estimated_fuel_cost_usd"],
            0,
        )

    def test_one_stop_accounts_for_initial_full_tank(self):
        FuelStation.objects.all().delete()

        self.create_station(
            opis_id=2001,
            name="Station at halfway point",
            longitude=self.station_longitude(0.5),
        )

        result = optimize_fuel_stops(
            route_geometry=self.make_route(600),
            route_distance_miles=600,
            max_range_miles=500,
            mpg=10,
            corridor_miles=20,
        )

        self.assertTrue(result["feasible"])
        self.assertEqual(len(result["stops"]), 1)

        stop = result["stops"][0]

        self.assertAlmostEqual(
            stop["estimated_gallons_purchased"],
            10.0,
            delta=0.5,
        )

        self.assertAlmostEqual(
            result["estimated_fuel_cost_usd"],
            30.0,
            delta=2.0,
        )

    def test_multiple_stops_are_selected(self):
        FuelStation.objects.all().delete()

        self.create_station(
            opis_id=3001,
            name="First Station",
            longitude=self.station_longitude(350 / 1100),
            price="3.0000",
        )

        self.create_station(
            opis_id=3002,
            name="Second Station",
            longitude=self.station_longitude(750 / 1100),
            price="3.0000",
        )

        result = optimize_fuel_stops(
            route_geometry=self.make_route(1100),
            route_distance_miles=1100,
            max_range_miles=500,
            mpg=10,
            corridor_miles=20,
        )

        self.assertTrue(result["feasible"])
        self.assertEqual(len(result["stops"]), 2)

        self.assertAlmostEqual(
            result["estimated_fuel_cost_usd"],
            180.0,
            delta=5.0,
        )

        self.assertAlmostEqual(
            result["stops"][0]["estimated_gallons_purchased"],
            25.0,
            delta=0.5,
        )

        self.assertAlmostEqual(
            result["stops"][1]["estimated_gallons_purchased"],
            35.0,
            delta=0.5,
        )

    def test_route_without_sufficient_stations_is_infeasible(self):
        FuelStation.objects.all().delete()

        result = optimize_fuel_stops(
            route_geometry=self.make_route(700),
            route_distance_miles=700,
            max_range_miles=500,
            mpg=10,
            corridor_miles=20,
        )

        self.assertFalse(result["feasible"])
        self.assertEqual(result["stops"], [])
        self.assertIsNone(
            result["estimated_fuel_cost_usd"]
        )

    def test_conflicting_prices_are_excluded(self):
        FuelPrice.objects.create(
            station=self.station,
            retail_price="4.0000",
        )

        result = optimize_fuel_stops(
            route_geometry=self.make_route(700),
            route_distance_miles=700,
            max_range_miles=500,
            mpg=10,
            corridor_miles=20,
        )

        self.assertEqual(
            result["stations_excluded_for_conflicting_prices"],
            1,
        )

    def test_invalid_range_is_rejected(self):
        with self.assertRaises(ValueError):
            optimize_fuel_stops(
                route_geometry=self.make_route(),
                route_distance_miles=100,
                max_range_miles=0,
            )

    def test_invalid_route_distance_is_rejected(self):
        with self.assertRaises(ValueError):
            optimize_fuel_stops(
                route_geometry=self.make_route(),
                route_distance_miles=0,
            )
