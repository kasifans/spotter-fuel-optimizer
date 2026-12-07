
"""
Fuel dataset ingestion, validation and preprocessing.

Source:
    data/fuel-prices.csv

Outputs:
    data/processed/fuel-prices-clean.csv
    data/processed/fuel-prices-non-us.csv
    data/processed/fuel-prices-rejected.csv
    data/processed/quality-report.json

The original source file is never modified.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


logger = logging.getLogger(__name__)


# Project root: spotter-fuel-optimizer/
PROJECT_ROOT = Path(__file__).resolve().parents[3]

DATA_DIR = PROJECT_ROOT / "data"
SOURCE_FILE = DATA_DIR / "fuel-prices.csv"
OUTPUT_DIR = DATA_DIR / "processed"


# Expected source schema
REQUIRED_COLUMNS = [
    "OPIS Truckstop ID",
    "Truckstop Name",
    "Address",
    "City",
    "State",
    "Rack ID",
    "Retail Price",
]


# United States: 50 states and District of Columbia.
US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE",
    "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
    "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
    "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}


# Canadian province and territory codes observed
# in the supplied assessment dataset.
CANADIAN_CODES = {
    "AB", "BC", "MB", "NB", "NS",
    "ON", "QC", "SK", "YT",
}


class DatasetProcessingError(Exception):
    """Raised when the source dataset cannot be processed."""


def load_dataset(source_file: Path = SOURCE_FILE) -> pd.DataFrame:
    """Load the original fuel-price CSV."""

    if not source_file.exists():
        raise FileNotFoundError(
            f"Fuel dataset not found: {source_file}"
        )

    try:
        df = pd.read_csv(source_file)
    except (pd.errors.ParserError, UnicodeDecodeError) as exc:
        raise DatasetProcessingError(
            f"Unable to parse source CSV: {exc}"
        ) from exc

    if df.empty:
        raise DatasetProcessingError(
            "The source dataset contains no records."
        )

    missing_columns = set(REQUIRED_COLUMNS) - set(df.columns)

    if missing_columns:
        raise DatasetProcessingError(
            f"Missing required columns: {sorted(missing_columns)}"
        )

    # Retain the expected schema and ordering.
    return df[REQUIRED_COLUMNS].copy()


def normalize_dataset(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize text and numeric fields."""

    result = df.copy()

    text_columns = [
        "Truckstop Name",
        "Address",
        "City",
        "State",
    ]

    for column in text_columns:
        result[column] = (
            result[column]
            .astype("string")
            .str.strip()
        )

        result[column] = result[column].replace(
            "", pd.NA
        )

    result["State"] = result["State"].str.upper()

    # Invalid numeric values become NaN and are rejected later.
    result["OPIS Truckstop ID"] = pd.to_numeric(
        result["OPIS Truckstop ID"],
        errors="coerce",
    )

    result["Rack ID"] = pd.to_numeric(
        result["Rack ID"],
        errors="coerce",
    )

    result["Retail Price"] = pd.to_numeric(
        result["Retail Price"],
        errors="coerce",
    )

    return result


def validate_dataset(
    df: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    Separate records into:

    1. Valid US fuel stations.
    2. Recognized Canadian records.
    3. Invalid or unsupported records.
    """

    df = normalize_dataset(df)

    # Remove only exact duplicates across all seven fields.
    # Different prices for the same station are preserved.
    deduplicated = df.drop_duplicates(
        subset=REQUIRED_COLUMNS,
        keep="first",
    ).copy()

    # Validate required fields.
    missing_mask = deduplicated[
        REQUIRED_COLUMNS
    ].isna().any(axis=1)

    # Validate identifiers: positive whole numbers.
    id_mask = (
        deduplicated["OPIS Truckstop ID"].notna()
        & (deduplicated["OPIS Truckstop ID"] > 0)
        & (
            deduplicated["OPIS Truckstop ID"]
            % 1 == 0
        )
    )

    rack_mask = (
        deduplicated["Rack ID"].notna()
        & (deduplicated["Rack ID"] > 0)
        & (
            deduplicated["Rack ID"] % 1 == 0
        )
    )

    # Validate fuel prices.
    price_mask = (
        deduplicated["Retail Price"].notna()
        & np.isfinite(deduplicated["Retail Price"])
        & (deduplicated["Retail Price"] > 0)
    )

    state = deduplicated["State"]

    us_mask = state.isin(US_STATE_CODES)
    canada_mask = state.isin(CANADIAN_CODES)

    # Unsupported state codes are not silently accepted.
    supported_location_mask = us_mask | canada_mask

    valid_common_mask = (
        ~missing_mask
        & id_mask
        & rack_mask
        & price_mask
    )

    # Invalid records are retained for inspection.
    rejected_mask = (
        ~valid_common_mask
        | ~supported_location_mask
    )

    rejected = deduplicated[
        rejected_mask
    ].copy()

    rejected["rejection_reason"] = ""

    for index in rejected.index:
        reasons = []

        if missing_mask.loc[index]:
            reasons.append("missing_required_field")

        if not id_mask.loc[index]:
            reasons.append("invalid_opis_id")

        if not rack_mask.loc[index]:
            reasons.append("invalid_rack_id")

        if not price_mask.loc[index]:
            reasons.append("invalid_retail_price")

        if not supported_location_mask.loc[index]:
            reasons.append("unsupported_state_code")

        rejected.loc[index, "rejection_reason"] = ";".join(
            reasons
        )

    # Valid records outside the USA are kept separately.
    non_us_mask = (
        valid_common_mask
        & canada_mask
    )

    non_us = deduplicated[
        non_us_mask
    ].copy()

    # Valid records inside the USA.
    clean_mask = (
        valid_common_mask
        & us_mask
    )

    clean = deduplicated[
        clean_mask
    ].copy()

    # Store identifiers as nullable-safe integer values.
    for frame in (clean, non_us, rejected):
        for column in (
            "OPIS Truckstop ID",
            "Rack ID",
        ):
            frame[column] = pd.array(
                frame[column],
                dtype="Int64",
            )

    return clean, non_us, rejected


def build_quality_report(
    original: pd.DataFrame,
    clean: pd.DataFrame,
    non_us: pd.DataFrame,
    rejected: pd.DataFrame,
) -> dict[str, Any]:
    """Generate a reproducible dataset quality report."""

    normalized_original = normalize_dataset(original)

    exact_duplicates = int(
        len(original)
        - len(
            normalized_original.drop_duplicates(
                subset=REQUIRED_COLUMNS
            )
        )
    )

    # OPIS ID audit.
    # Each OPIS ID represents a station candidate.
    # Multiple rows may contain separate price observations.
    opis_group = clean.groupby("OPIS Truckstop ID")

    records_per_opis_id = opis_group.size()

    unique_opis_ids = int(
        clean["OPIS Truckstop ID"].nunique()
    )

    opis_ids_with_multiple_records = int(
        (records_per_opis_id > 1).sum()
    )

    records_belonging_to_repeated_opis_ids = int(
        records_per_opis_id[
            records_per_opis_id > 1
        ].sum()
    )

    opis_ids_with_multiple_prices = int(
        (
            opis_group["Retail Price"].nunique() > 1
        ).sum()
    )

    report = {
        "dataset": "Spotter Fuel Price Dataset",
        "source_file": str(SOURCE_FILE.name),

        "total_source_records": int(len(original)),
        "exact_duplicates_removed": exact_duplicates,

        "unique_records_after_deduplication": int(
            len(original) - exact_duplicates
        ),

        "valid_us_records": int(len(clean)),
        "recognized_non_us_records": int(len(non_us)),
        "rejected_records": int(len(rejected)),

        # Station-level metrics.
        "unique_us_stations": unique_opis_ids,
        "unique_opis_ids": unique_opis_ids,

        # Repeated OPIS ID analysis.
        "opis_ids_with_multiple_records": (
            opis_ids_with_multiple_records
        ),

        "records_belonging_to_repeated_opis_ids": (
            records_belonging_to_repeated_opis_ids
        ),

        "opis_ids_with_multiple_prices": (
            opis_ids_with_multiple_prices
        ),

        "unique_states": int(
            clean["State"].nunique()
        ),

        "price_statistics": {
            "minimum": (
                round(
                    float(clean["Retail Price"].min()),
                    4,
                )
                if not clean.empty else None
            ),

            "maximum": (
                round(
                    float(clean["Retail Price"].max()),
                    4,
                )
                if not clean.empty else None
            ),

            "average": (
                round(
                    float(clean["Retail Price"].mean()),
                    4,
                )
                if not clean.empty else None
            ),
        },

        "records_by_state": {
            str(state): int(count)
            for state, count in (
                clean["State"]
                .value_counts()
                .sort_index()
                .items()
            )
        },

        "records_by_rejection_reason": (
            rejected["rejection_reason"]
            .value_counts()
            .to_dict()
        ) if not rejected.empty else {},
    }

    return report


def process_dataset(
    source_file: Path = SOURCE_FILE,
    output_dir: Path = OUTPUT_DIR,
) -> dict[str, Any]:
    """Execute the complete preprocessing pipeline."""

    logger.info("Loading fuel-price dataset")

    original = load_dataset(source_file)

    logger.info(
        "Loaded %s source records",
        len(original),
    )

    clean, non_us, rejected = validate_dataset(original)

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    # Export cleaned US records.
    clean.to_csv(
        output_dir / "fuel-prices-clean.csv",
        index=False,
    )

    # Export recognized non-US records.
    non_us.to_csv(
        output_dir / "fuel-prices-non-us.csv",
        index=False,
    )

    # Export rejected records for manual inspection.
    rejected.to_csv(
        output_dir / "fuel-prices-rejected.csv",
        index=False,
    )

    report = build_quality_report(
        original,
        clean,
        non_us,
        rejected,
    )

    # Save quality report.
    with open(
        output_dir / "quality-report.json",
        "w",
        encoding="utf-8",
    ) as file:
        json.dump(
            report,
            file,
            indent=4,
        )

    logger.info("Dataset processing completed")

    return report


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    result = process_dataset()

    print(
        json.dumps(
            result,
            indent=4,
        )
    )
