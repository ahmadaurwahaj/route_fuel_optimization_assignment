"""Fuel-station model: a single table indexed for the corridor search."""

from django.contrib.gis.db import models


class FuelStation(models.Model):
    opis_id = models.CharField(max_length=32, unique=True)  # natural key for dedupe
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=128)
    state = models.CharField(max_length=2)
    retail_price = models.DecimalField(max_digits=7, decimal_places=4)

    # Geography point (SRID 4326) so ST_DWithin/ST_Distance answer in metres;
    # spatial_index=True gives the GiST index the corridor query rides on.
    location = models.PointField(geography=True, spatial_index=True)

    EXIT, HIGHWAY, CENTROID = "exit", "highway", "centroid"
    geocode_source = models.CharField(
        max_length=16,
        choices=[
            (EXIT, "highway exit"),
            (HIGHWAY, "highway snap"),
            (CENTROID, "city centroid"),
        ],
        default=CENTROID,
    )

    class Meta:
        indexes = [
            models.Index(fields=["retail_price"], name="fuelstation_price_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.city}, {self.state}) @ ${self.retail_price}"
