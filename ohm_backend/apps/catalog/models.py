from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator, RegexValidator
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator, RegexValidator

from apps.billing.constants import BookingType
from .storage import TenantMediaCloudinaryStorage


def tenant_photo_upload_to(instance, filename):
    """Keep catalog photo assets in a separate Cloudinary folder per tenant."""
    from pathlib import PurePath

    schema_name = getattr(connection, "schema_name", "public") or "public"
    return f"media/entity_photos/{schema_name}/{PurePath(filename).name}"


class Photos(models.Model):
    image = models.ImageField(
        upload_to=tenant_photo_upload_to,
        storage=TenantMediaCloudinaryStorage(),
    )
    is_primary = models.BooleanField(default=False)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")

    class Meta:
        ordering = ["-is_primary", "uploaded_at"]

    def __str__(self):
        return f"Photo {self.id} (Primary={self.is_primary})"


class Venue(models.Model):
    OCCUPANCY_TYPES = [
        "SINGLE",
        "DOUBLE",
        "TRIPLE",
        "QUADRUPLE",
        "TWIN_SHARING",
        "DOUBLE_SHARING",
        "MULTIPLE_SHARING",
        "DORMITORY",
        "FAMILY",
        "MIXED",
    ]

    photos = GenericRelation(Photos, related_query_name="venue_photos")
    logo = models.ImageField(upload_to="logo_image/", null=True, blank=True)

    manager = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="managed_venues",
    )
    staff = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="assigned_venues",
        blank=True,
        help_text="Staff assigned to this venue",
    )

    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    location = models.OneToOneField(
        "billing.Location",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="venue_location",
    )
    contact = models.CharField(max_length=15, blank=True, null=True)
    website = models.URLField(max_length=500, blank=True, null=True, help_text="Official website")

    capacity = models.PositiveIntegerField(default=0, help_text="Total pax capacity")
    rooms = models.PositiveSmallIntegerField(default=0)
    floors = models.PositiveSmallIntegerField(default=0)
    packages = GenericRelation("billing.Package", related_query_name="venue_packages")

    amenities = models.JSONField(default=list, blank=True, null=True)
    occupancy_types = models.JSONField(
        default=list,
        blank=True,
    )
    is_active = models.BooleanField(default=True)
    is_deleted = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def soft_delete(self):
        self.is_active = False
        self.is_deleted = True
        self.save()

    def __str__(self):
        return f"{self.name} ({self.id})"

    class Meta:
        indexes = [
            models.Index(fields=["is_active", "is_deleted"]),
        ]


class Service(models.Model):
    photos = GenericRelation(Photos, related_query_name="service_photos")
    logo = models.ImageField(upload_to="logo_image/", null=True, blank=True)

    manager = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="managed_services",
    )
    staff = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="assigned_services",
        blank=True,
        help_text="Staff assigned to this service",
    )
    venue = models.ManyToManyField(Venue, blank=True, related_name="services_of_venue")
    service_type = models.CharField(
        max_length=25,
        choices=BookingType.choices,
        default=BookingType.OPD,
        db_index=True,
    )
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=100, blank=True)

    contact = models.CharField(max_length=15, blank=True, null=True)
    website = models.URLField(max_length=500, blank=True, null=True)
    packages = GenericRelation("billing.Package", related_query_name="service_packages")

    tags = models.JSONField(default=list, blank=True)
    quick_info = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)
    is_deleted = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def soft_delete(self):
        self.is_active = False
        self.is_deleted = True
        self.save(update_fields=["is_active", "is_deleted"])

    def __str__(self):
        return f"{self.name} ({self.id})"

    class Meta:
        indexes = [
            models.Index(fields=["service_type"]),
        ]


class Resource(models.Model):
    photos = GenericRelation(Photos, related_query_name="resource_photos")

    external_handle = models.CharField(max_length=200, unique=True, null=True, blank=True)
    import_metadata = models.JSONField(default=dict, blank=True)
    name = models.CharField(max_length=200)
    brand = models.CharField(max_length=120, blank=True)
    category = models.CharField(max_length=120, blank=True, db_index=True)
    category_ref = models.ForeignKey(
        "ResourceCategory", on_delete=models.PROTECT, null=True, blank=True, related_name="resources",
    )
    reorder_level = models.PositiveIntegerField(default=5)
    address = models.TextField(blank=True)
    description = models.TextField(blank=True)
    rent_price_per_unit_per_day = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tags = models.JSONField(default=list, blank=True, null=True)

    is_active = models.BooleanField(default=True)
    is_deleted = models.BooleanField(default=False)

    venues = models.ManyToManyField(
        Venue, through="VenueStock", through_fields=("resource", "venue"),
        related_name="stock_resources",
    )
    service = models.ForeignKey(Service, on_delete=models.SET_NULL, null=True, blank=True, related_name="resources_of_service")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def _stock_totals(self):
        if "_physical" in self.__dict__:
            return {"physical": self._physical, "allocated": self._allocated}
        from django.db.models import Sum
        return self.venue_stock.aggregate(
            physical=Sum("physical_quantity"), allocated=Sum("allocated_quantity"),
        )

    @property
    def total_quantity(self):
        return self._stock_totals()["physical"] or 0

    @property
    def available_quantity(self):
        totals = self._stock_totals()
        return (totals["physical"] or 0) - (totals["allocated"] or 0)

    @property
    def has_variants(self):
        return self.variants.exclude(option_values={}).exists()

    def soft_delete(self):
        self.is_active = False
        self.is_deleted = True
        self.save(update_fields=["is_active", "is_deleted"])

    def __str__(self):
        return self.name

    class Meta:
        indexes = [
            models.Index(fields=["is_active"]),
        ]


def generate_variant_sku():
    from uuid import uuid4
    return f"SKU-{uuid4().hex.upper()}"


class ResourceVariant(models.Model):
    name = models.CharField(max_length=200, blank=True, default="")
    sku = models.CharField(max_length=100, unique=True, default=generate_variant_sku)
    resource = models.ForeignKey(Resource, on_delete=models.CASCADE, related_name="variants")
    # {} for a product with no options (e.g. Underpad, Cotton Roll)
    option_values = models.JSONField(default=dict, blank=True)  # {"Type": "Latex - Blue", "Quantity": "Box of 100s"}

    price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    compare_at_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)  # MRP

    is_active = models.BooleanField(default=True)  # False = hidden / unavailable

    def _stock_totals(self):
        if "_physical" in self.__dict__:
            return {"physical": self._physical, "allocated": self._allocated}
        from django.db.models import Sum
        stocks = self.venue_stock.all() if self.option_values else VenueStock.objects.filter(
            resource_id=self.resource_id, variant__isnull=True,
        )
        return stocks.aggregate(physical=Sum("physical_quantity"), allocated=Sum("allocated_quantity"))

    @property
    def total_quantity(self):
        return self._stock_totals()["physical"] or 0

    @property
    def available_quantity(self):
        totals = self._stock_totals()
        return (totals["physical"] or 0) - (totals["allocated"] or 0)

    def __str__(self):
        values = self.option_values.values() if isinstance(self.option_values, dict) else []
        label = " / ".join(str(v) for v in values)
        return f"{self.resource.name} - {label}" if label else self.resource.name


class VenueStock(models.Model):
    venue = models.ForeignKey(Venue, on_delete=models.PROTECT, related_name="stock_entries", null=True, blank=True)
    resource = models.ForeignKey(Resource, on_delete=models.PROTECT, related_name="venue_stock")
    variant = models.ForeignKey(
        ResourceVariant, on_delete=models.PROTECT, null=True, blank=True,
        related_name="venue_stock",
    )
    storage_location = models.CharField(max_length=200, blank=True, default="")
    physical_quantity = models.PositiveIntegerField(default=0)
    allocated_quantity = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def available_quantity(self):
        return self.physical_quantity - self.allocated_quantity

    @property
    def status(self):
        if self.available_quantity <= 0:
            return "Out of stock"
        return "Low stock" if self.available_quantity <= self.resource.reorder_level else "In stock"

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(allocated_quantity__lte=models.F("physical_quantity")),
                name="venue_stock_allocated_lte_physical",
            ),
            models.UniqueConstraint(
                fields=["venue", "resource", "storage_location"],
                condition=models.Q(variant__isnull=True),
                name="unique_venue_stock_no_variant",
            ),
            models.UniqueConstraint(
                fields=["resource", "storage_location"],
                condition=models.Q(venue__isnull=True, variant__isnull=True),
                name="unique_unassigned_stock",
            ),
            models.UniqueConstraint(
                fields=["resource", "variant", "storage_location"],
                condition=models.Q(venue__isnull=True, variant__isnull=False),
                name="unique_unassigned_variant_stock",
            ),
            models.UniqueConstraint(
                fields=["venue", "resource", "variant", "storage_location"],
                condition=models.Q(variant__isnull=False),
                name="unique_venue_stock_variant",
            ),
        ]


class ResourceCategory(models.Model):
    name = models.CharField(max_length=120, unique=True)

    def __str__(self):
        return self.name


def validate_invoice_size(file):
    if file.size > 10 * 1024 * 1024:
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoice file must be at most 10 MB.")




class Vendor(models.Model):
    name = models.CharField(max_length=200, unique=True)
    phone = models.CharField(
        max_length=10, validators=[RegexValidator(r"^[0-9]{10}$", "Enter exactly 10 digits.")],
    )
    gstin = models.CharField(max_length=15, blank=True)

    def __str__(self):
        return self.name


class StockReceipt(models.Model):
    class GSTType(models.TextChoices):
        INTRASTATE = "INTRASTATE", "Intrastate"
        INTERSTATE = "INTERSTATE", "Interstate"
        NONE = "NONE", "No GST"

    stock = models.ForeignKey(VenueStock, on_delete=models.PROTECT, related_name="receipts")
    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name="stock_receipts")
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    unit_cost = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(0)])
    gst_type = models.CharField(max_length=12, choices=GSTType.choices, default=GSTType.NONE)
    gst_rate = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    invoice_number = models.CharField(max_length=100)
    invoice_date = models.DateField()
    invoice_file = models.FileField(upload_to="stock_receipts/", validators=[
        FileExtensionValidator(["pdf", "jpg", "jpeg", "png", "webp"]), validate_invoice_size,
    ])
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def cgst_rate(self):
        return self.gst_rate / 2 if self.gst_type == self.GSTType.INTRASTATE else 0

    @property
    def sgst_rate(self):
        return self.cgst_rate

    @property
    def igst_rate(self):
        return self.gst_rate if self.gst_type == self.GSTType.INTERSTATE else 0
