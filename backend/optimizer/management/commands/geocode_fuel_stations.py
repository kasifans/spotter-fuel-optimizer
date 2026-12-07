import csv
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from optimizer.models import FuelStation
from optimizer.services.geocoding_service import FuelStationGeocoder


SUMMARY_FIELDS = [
    "station_id",
    "station_name",
    "station_address",
    "city",
    "state",
    "rack_id",
    "status",
    "matched_name",
    "matched_address",
    "latitude",
    "longitude",
    "name_similarity",
    "identity_score",
    "reference_match",
    "station_number",
    "candidate_reference",
    "road_match",
    "state_match",
    "location_evidence",
    "nearby_feature_corroboration",
    "corroborating_osm_ids",
    "distance_to_corroborating_feature_m",
    "highway_geometry_match",
    "highway_search_status",
    "highway_search_radius_m",
    "highway_match_threshold_m",
    "highway_elements_returned",
    "highway_matching_way_count",
    "highway_matched_road_refs",
    "highway_closest_distance_m",
    "highway_error",
    "highway_endpoint_used",
    "highway_attempted_endpoints",
    "highway_http_status",
    "highway_response_content_type",
    "highway_response_snippet",
    "highway_endpoint_diagnostics",
    "highway_proximity",
    "hgv_access",
    "distance_from_city_m",
    "osm_type",
    "osm_id",
    "source",
    "reason",
    "candidate_count",
    "discovered_candidate_count",
    "eligible_match_count",
    "candidate_diagnostics_json",
]

CANDIDATE_FIELDS = [
    "station_id",
    "station_name",
    "candidate_index",
    "disposition",
    "rejection_reasons",
    "candidate_name",
    "candidate_address",
    "candidate_latitude",
    "candidate_longitude",
    "candidate_street",
    "candidate_house_number",
    "identity_score",
    "reference_match",
    "station_number",
    "candidate_reference",
    "state_match",
    "road_match",
    "location_evidence",
    "nearby_feature_corroboration",
    "corroborating_osm_ids",
    "distance_to_corroborating_feature_m",
    "highway_geometry_match",
    "highway_search_status",
    "highway_search_radius_m",
    "highway_match_threshold_m",
    "highway_elements_returned",
    "highway_matching_way_count",
    "highway_matched_road_refs",
    "highway_closest_distance_m",
    "highway_error",
    "highway_endpoint_used",
    "highway_attempted_endpoints",
    "highway_http_status",
    "highway_response_content_type",
    "highway_response_snippet",
    "highway_endpoint_diagnostics_json",
    "highway_proximity_json",
    "distance_from_city_m",
    "hgv_access",
    "osm_type",
    "osm_id",
    "discovery_sources",
    "osm_tags_json",
]


class Command(BaseCommand):
    help = (
        "Geocode pending fuel stations and generate station-level "
        "and candidate-level audit CSV reports."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=10,
            help="Maximum number of pending stations to process (default: 10).",
        )
        parser.add_argument(
            "--delay",
            type=float,
            default=2.0,
            help="Delay in seconds between stations (default: 2).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Do not modify station records.",
        )

    def handle(self, *args, **options):
        limit = options["limit"]
        delay = options["delay"]
        dry_run = options["dry_run"]

        if limit <= 0:
            raise CommandError("--limit must be greater than zero.")
        if delay < 0:
            raise CommandError("--delay cannot be negative.")

        stations = list(
            FuelStation.objects.filter(
                geocoding_status=FuelStation.GeocodingStatus.PENDING
            ).order_by("opis_id")[:limit]
        )

        if not stations:
            self.stdout.write(self.style.WARNING("No pending stations found."))
            return

        report_dir = (
            Path(settings.BASE_DIR).parent
            / "data"
            / "processed"
            / "geocoding_reports"
        )
        report_dir.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        summary_path = report_dir / f"geocoding_report_{timestamp}.csv"
        candidate_path = report_dir / f"geocoding_candidates_{timestamp}.csv"

        self.stdout.write(f"Starting geocoding for {len(stations)} stations.")
        self.stdout.write(f"Mode: {'DRY RUN' if dry_run else 'LIVE'}")
        self.stdout.write(f"Summary report: {summary_path}")
        self.stdout.write(f"Candidate report: {candidate_path}")

        geocoder = FuelStationGeocoder()
        counts = {
            "VERIFIED": 0,
            "REVIEW_REQUIRED": 0,
            "FAILED": 0,
            "NOT_FOUND": 0,
        }

        try:
            with (
                summary_path.open("w", newline="", encoding="utf-8-sig") as summary_file,
                candidate_path.open("w", newline="", encoding="utf-8-sig") as candidate_file,
            ):
                summary_writer = csv.DictWriter(
                    summary_file,
                    fieldnames=SUMMARY_FIELDS,
                    extrasaction="ignore",
                )
                candidate_writer = csv.DictWriter(
                    candidate_file,
                    fieldnames=CANDIDATE_FIELDS,
                    extrasaction="ignore",
                )
                summary_writer.writeheader()
                candidate_writer.writeheader()

                for index, station in enumerate(stations, start=1):
                    self.stdout.write(
                        f"\n[{index}/{len(stations)}] Processing station "
                        f"{station.opis_id}: {station.name}"
                    )

                    result = geocoder.geocode_station(
                        station,
                        dry_run=dry_run,
                    )

                    status = result.get("status", "FAILED")
                    if status not in counts:
                        status = "FAILED"
                    counts[status] += 1

                    diagnostics = result.get("candidate_diagnostics", []) or []

                    summary_row = {
                        "station_id": station.opis_id,
                        "station_name": station.name,
                        "station_address": station.address,
                        "city": station.city,
                        "state": station.state,
                        "rack_id": station.rack_id,
                        **result,
                        "corroborating_osm_ids": json.dumps(
                            result.get("corroborating_osm_ids", []),
                            ensure_ascii=False,
                        ),
                        "highway_matched_road_refs": ";".join(
                            result.get("highway_matched_road_refs", []) or []
                        ),
                        "highway_attempted_endpoints": ";".join(
                            result.get("highway_attempted_endpoints", []) or []
                        ),
                        "highway_proximity": json.dumps(
                            result.get("highway_proximity", {}) or {},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                        "highway_endpoint_diagnostics": json.dumps(
                            result.get("highway_endpoint_diagnostics", []) or [],
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                        "candidate_diagnostics_json": json.dumps(
                            diagnostics,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    }
                    summary_writer.writerow(summary_row)
                    summary_file.flush()

                    if diagnostics:
                        for candidate_index, diagnostic in enumerate(diagnostics, start=1):
                            candidate_row = {
                                "station_id": station.opis_id,
                                "station_name": station.name,
                                "candidate_index": candidate_index,
                                **{
                                    key: value
                                    for key, value in diagnostic.items()
                                    if key in CANDIDATE_FIELDS
                                },
                                "rejection_reasons": ";".join(
                                    diagnostic.get("rejection_reasons", []) or []
                                ),
                                "corroborating_osm_ids": ";".join(
                                    str(value)
                                    for value in diagnostic.get("corroborating_osm_ids", []) or []
                                ),
                                "discovery_sources": ";".join(
                                    diagnostic.get("discovery_sources", []) or []
                                ),
                                "highway_matched_road_refs": ";".join(
                                    diagnostic.get("highway_matched_road_refs", []) or []
                                ),
                                "highway_attempted_endpoints": ";".join(
                                    diagnostic.get("highway_attempted_endpoints", []) or []
                                ),
                                "highway_proximity_json": json.dumps(
                                    diagnostic.get("highway_proximity", {}) or {},
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                                "highway_endpoint_diagnostics_json": json.dumps(
                                    diagnostic.get("highway_endpoint_diagnostics", []) or [],
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                                "osm_tags_json": json.dumps(
                                    diagnostic.get("osm_tags", {}) or {},
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            }
                            candidate_writer.writerow(candidate_row)
                    else:
                        candidate_writer.writerow({
                            "station_id": station.opis_id,
                            "station_name": station.name,
                            "candidate_index": 0,
                            "disposition": "no_candidates_discovered",
                            "rejection_reasons": "no_candidate_features_returned",
                        })
                    candidate_file.flush()

                    reason = result.get("reason", "")
                    if status == "VERIFIED":
                        self.stdout.write(self.style.SUCCESS("VERIFIED"))
                    elif status == "REVIEW_REQUIRED":
                        self.stdout.write(
                            self.style.WARNING(
                                f"REVIEW REQUIRED: {reason} "
                                f"(candidates discovered: {len(diagnostics)})"
                            )
                        )
                    else:
                        self.stdout.write(self.style.ERROR(f"{status}: {reason}"))

                    # In live mode, the geocoder persists VERIFIED records.
                    # This command records non-verified statuses for tracking.
                    if not dry_run and status != "VERIFIED":
                        station.geocoding_status = status
                        station.save(update_fields=["geocoding_status"])

                    if delay and index < len(stations):
                        time.sleep(delay)

        except OSError as exc:
            raise CommandError(f"Could not write geocoding reports: {exc}") from exc

        self.stdout.write("\n" + "=" * 45)
        self.stdout.write("GEOCODING BATCH SUMMARY")
        self.stdout.write("=" * 45)
        self.stdout.write(f"Processed: {len(stations)}")
        for status, count in counts.items():
            self.stdout.write(f"{status}: {count}")

        self.stdout.write(f"\nSummary CSV: {summary_path}")
        self.stdout.write(f"Candidate CSV: {candidate_path}")

        if dry_run:
            self.stdout.write(
                self.style.SUCCESS(
                    "Dry run completed. No database records were changed."
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS("Live geocoding batch completed.")
            )
