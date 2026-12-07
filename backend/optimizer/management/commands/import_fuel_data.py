
"""
Import the cleaned fuel-price dataset into the database.

Source:
    data/processed/fuel-prices-clean.csv

Behavior:
    - One FuelStation per unique OPIS Truckstop ID.
    - One FuelPrice per valid source price observation.
    - Deterministic canonical station names.
    - Atomic replacement on every run.
    - No duplicate accumulation on repeated runs.

Run:
    python manage.py import_fuel_data
"""

from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
import math

import pandas as pd

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from optimizer.models import FuelStation, FuelPrice


COLUMNS = [
    "OPIS Truckstop ID",
    "Truckstop Name",
    "Address",
    "City",
    "State",
    "Rack ID",
    "Retail Price",
]


class Command(BaseCommand):
    help = "Import cleaned US fuel stations and price observations."

    def handle(self, *args, **options):
        project_root = Path(settings.BASE_DIR).parent

        source_file = (
            project_root
            / "data"
            / "processed"
            / "fuel-prices-clean.csv"
        )

        if not source_file.exists():
            raise CommandError(
                f"Cleaned fuel dataset not found: {source_file}"
            )

        self.stdout.write(f"Reading dataset: {source_file}")

        try:
            df = pd.read_csv(source_file)
        except Exception as exc:
            raise CommandError(
                f"Unable to read cleaned dataset: {exc}"
            ) from exc

        missing_columns = set(COLUMNS) - set(df.columns)

        if missing_columns:
            raise CommandError(
                f"Dataset is missing columns: {sorted(missing_columns)}"
            )

        df = df[COLUMNS].copy()

        if df.empty:
            raise CommandError(
                "The cleaned dataset contains no records."
            )

        if df.isna().any().any():
            raise CommandError(
                "The cleaned dataset contains missing required values."
            )

        # Validate numeric columns before changing the database.
        for column in (
            "OPIS Truckstop ID",
            "Rack ID",
            "Retail Price",
        ):
            df[column] = pd.to_numeric(
                df[column],
                errors="coerce",
            )

            if df[column].isna().any():
                raise CommandError(
                    f"Invalid numeric values found in {column}."
                )

        for column in ("OPIS Truckstop ID", "Rack ID"):
            values = df[column]

            if (
                not values.map(
                    lambda value: float(value).is_integer()
                ).all()
                or (values <= 0).any()
            ):
                raise CommandError(
                    f"{column} must contain positive whole numbers."
                )

        if not df["Retail Price"].map(
            lambda value: (
                math.isfinite(float(value)) and float(value) > 0
            )
        ).all():
            raise CommandError(
                "Retail prices must be positive finite numbers."
            )

        # Normalize station text.
        text_columns = [
            "Truckstop Name",
            "Address",
            "City",
            "State",
        ]

        for column in text_columns:
            df[column] = (
                df[column]
                .astype(str)
                .str.strip()
            )

        df["State"] = df["State"].str.upper()

        if (df[text_columns] == "").any().any():
            raise CommandError(
                "Empty station text values were found."
            )

        # Ensure station metadata is consistent for each OPIS ID.
        metadata_columns = [
            "Address",
            "City",
            "State",
            "Rack ID",
        ]

        grouped = df.groupby(
            "OPIS Truckstop ID",
            sort=True,
        )

        for column in metadata_columns:
            conflicts = grouped[column].nunique()

            if (conflicts > 1).any():
                conflicting_ids = (
                    conflicts[conflicts > 1]
                    .index.tolist()[:10]
                )

                raise CommandError(
                    f"Conflicting {column} values for OPIS IDs: "
                    f"{conflicting_ids}"
                )

        # Select a deterministic canonical name:
        # most frequent name, then alphabetical order for ties.
        station_records = []

        for opis_id, group in grouped:
            name_counts = Counter(
                group["Truckstop Name"].tolist()
            )

            canonical_name = sorted(
                name_counts.items(),
                key=lambda item: (
                    -item[1],
                    item[0].casefold(),
                    item[0],
                ),
            )[0][0]

            first_record = group.iloc[0]

            station_records.append(
                FuelStation(
                    opis_id=int(opis_id),
                    name=canonical_name,
                    address=first_record["Address"],
                    city=first_record["City"],
                    state=first_record["State"],
                    rack_id=int(first_record["Rack ID"]),
                )
            )

        expected_station_count = len(station_records)
        expected_price_count = len(df)

        self.stdout.write(
            f"Prepared {expected_station_count} unique stations."
        )

        self.stdout.write(
            f"Prepared {expected_price_count} price observations."
        )

        try:
            # Atomic replacement: a failed import rolls back
            # the deletion and all newly inserted records.
            with transaction.atomic():
                FuelPrice.objects.all().delete()
                FuelStation.objects.all().delete()

                FuelStation.objects.bulk_create(
                    station_records,
                    batch_size=1000,
                )

                stations_by_opis_id = FuelStation.objects.in_bulk(
                    field_name="opis_id"
                )

                price_records = []

                price_columns = df[
                    ["OPIS Truckstop ID", "Retail Price"]
                ]

                for opis_id, price_value in price_columns.itertuples(
                    index=False,
                    name=None,
                ):
                    station = stations_by_opis_id.get(
                        int(opis_id)
                    )

                    if station is None:
                        raise CommandError(
                            f"Station {opis_id} was not created."
                        )

                    try:
                        price = Decimal(str(price_value))
                    except (InvalidOperation, ValueError) as exc:
                        raise CommandError(
                            f"Invalid price for OPIS ID {opis_id}."
                        ) from exc

                    price_records.append(
                        FuelPrice(
                            station=station,
                            retail_price=price,
                        )
                    )

                FuelPrice.objects.bulk_create(
                    price_records,
                    batch_size=1000,
                )

                actual_station_count = FuelStation.objects.count()
                actual_price_count = FuelPrice.objects.count()

                if actual_station_count != expected_station_count:
                    raise CommandError(
                        f"Station count mismatch: expected "
                        f"{expected_station_count}, got "
                        f"{actual_station_count}."
                    )

                if actual_price_count != expected_price_count:
                    raise CommandError(
                        f"Price count mismatch: expected "
                        f"{expected_price_count}, got "
                        f"{actual_price_count}."
                    )

        except Exception as exc:
            if isinstance(exc, CommandError):
                raise

            raise CommandError(
                f"Fuel dataset import failed: {exc}"
            ) from exc

        self.stdout.write("")

        self.stdout.write(
            self.style.SUCCESS(
                "Fuel dataset imported successfully."
            )
        )

        self.stdout.write(
            f"Fuel stations imported: {actual_station_count}"
        )

        self.stdout.write(
            f"Fuel price observations imported: {actual_price_count}"
        )

        self.stdout.write(
            "Station coordinates are currently empty; "
            "they will be populated during geocoding."
        )