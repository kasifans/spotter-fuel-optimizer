
from django.db import models
from django.utils import timezone


class FuelStation(models.Model):

    class GeocodingStatus(models.TextChoices):
        PENDING = "PENDING", "Pending"
        VERIFIED = "VERIFIED", "Verified"
        REVIEW_REQUIRED = "REVIEW_REQUIRED", "Review Required"
        NOT_FOUND = "NOT_FOUND", "Not Found"
        FAILED = "FAILED", "Failed"

    opis_id = models.BigIntegerField(unique=True, db_index=True)
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=500)
    city = models.CharField(max_length=120)
    state = models.CharField(max_length=2, db_index=True)
    rack_id = models.BigIntegerField()

    # Geographic coordinates
    latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
    )
    longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
    )

    # Geocoding verification and provenance
    geocoding_status = models.CharField(
        max_length=20,
        choices=GeocodingStatus.choices,
        default=GeocodingStatus.PENDING,
        db_index=True,
    )
    geocoding_source = models.CharField(
        max_length=30,
        blank=True,
        default="",
    )
    osm_type = models.CharField(
        max_length=10,
        blank=True,
        default="",
    )
    osm_id = models.BigIntegerField(
        null=True,
        blank=True,
        db_index=True,
    )
    geocoding_confidence = models.DecimalField(
        max_digits=4,
        decimal_places=3,
        null=True,
        blank=True,
    )
    geocoded_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["opis_id"]
        verbose_name = "Fuel Station"
        verbose_name_plural = "Fuel Stations"

    def __str__(self):
        return f"{self.name} ({self.opis_id})"


class FuelPrice(models.Model):
    station = models.ForeignKey(
        FuelStation,
        on_delete=models.CASCADE,
        related_name="prices",
    )
    retail_price = models.DecimalField(
        max_digits=8,
        decimal_places=4,
    )

    class Meta:
        ordering = ["station_id", "retail_price"]
        verbose_name = "Fuel Price"
        verbose_name_plural = "Fuel Prices"
        indexes = [
            models.Index(
                fields=["station", "retail_price"],
                name="station_price_idx",
            ),
        ]

    def __str__(self):
        return f"{self.station.name}: ${self.retail_price}"
