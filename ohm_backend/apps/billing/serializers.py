"""
apps/billing/serializers.py
────────────────────────────
DRF serializers for all billing, quotation, order, and invoice models.
"""

import datetime
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from apps.catalog.models import Resource, ResourceVariant, Service, Venue

from .constants import (
    BookingStatus,
    BookingType,
    InvoiceStatus,
    MANUAL_STATUS_TRANSITIONS,
    PAYMENT_METHOD_NORMALIZE,
    QuoteLineKind,
    Uom,
)
from .utils import (
    resolve_invoice_address,
    resolve_invoice_location_info,
    resolve_order_location_info,
)
from .models import (
    ContactBooking,
    Invoice,
    InvoiceItem,
    Location,
    Package,
    Patient,
    PatientDocument,
    PatientDocumentFile,
    Payment,
    PrimaryOrder,
    Quote,
    QuoteEvent,
    QuoteLine,
    QuoteTaxSettings,
    SecondaryOrder,
    TernaryOrder,
)


# ---------------------------------------------------------------------------
# Patient & Location Serializers
# ---------------------------------------------------------------------------

class LocationSerializer(serializers.ModelSerializer):
    full_address = serializers.SerializerMethodField(read_only=True)
    user_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Location
        fields = "__all__"

    def get_full_address(self, obj):
        return obj.full_address()

    def get_user_name(self, obj):
        return obj.user.get_full_name() if obj.user_id else None


class PackageSerializer(serializers.ModelSerializer):
    belongs_to_type = serializers.CharField(source="content_type.model", read_only=True, allow_null=True)

    class Meta:
        model = Package
        fields = "__all__"


class PatientMiniSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="get_full_name", read_only=True)

    class Meta:
        model = Patient
        fields = ("id", "patient_id", "name", "email", "phone", "age", "emergency_contact", "emergency_phone")


class PatientDocumentFileSerializer(serializers.ModelSerializer):
    class Meta:
        model = PatientDocumentFile
        fields = "__all__"


class PatientDocumentSerializer(serializers.ModelSerializer):
    files = PatientDocumentFileSerializer(many=True, read_only=True)
    patient_name = serializers.CharField(source="patient.get_full_name", read_only=True, default=None)

    class Meta:
        model = PatientDocument
        fields = "__all__"


class PatientSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    location_type = serializers.SerializerMethodField()
    onboading_date = serializers.SerializerMethodField()
    booking_locality = serializers.SerializerMethodField()
    emr_count = serializers.SerializerMethodField()

    class Meta:
        model = Patient
        fields = "__all__"
        read_only_fields = ("patient_id", "registration_date", "updated_at")

    def get_full_name(self, obj):
        return obj.get_full_name()

    def get_location_type(self, obj):
        return getattr(obj, "location_type", None)

    def get_onboading_date(self, obj):
        return getattr(obj, "onboading_date", obj.registration_date)

    def get_booking_locality(self, obj):
        return getattr(obj, "booking_locality", None)

    def get_emr_count(self, obj):
        if hasattr(obj, "emr_count"):
            return obj.emr_count
        return obj.documents.count() if obj.pk else 0


class ContactBookingSerializer(serializers.ModelSerializer):
    patient_name = serializers.CharField(source="patient.get_full_name", read_only=True, default=None)
    service_name = serializers.CharField(source="service.name", read_only=True, default=None)
    booked_by_email = serializers.CharField(source="booked_by.email", read_only=True, default=None)

    class Meta:
        model = ContactBooking
        fields = [
            "id", "patient", "patient_name", "booked_by", "booked_by_email",
            "service", "service_name", "address", "start_date", "end_date",
            "description", "created_at", "updated_at",
        ]
        read_only_fields = ("id", "created_at", "updated_at")

    def create(self, validated_data):
        request = self.context.get("request")
        if request and request.user.is_authenticated and "booked_by" not in validated_data:
            validated_data["booked_by"] = request.user
        return super().create(validated_data)

    def validate(self, attrs):
        start = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end = attrs.get("end_date", getattr(self.instance, "end_date", None))
        if start and end and start > end:
            raise serializers.ValidationError({"end_date": "End date must be on or after start date."})
        return attrs


# ---------------------------------------------------------------------------
# Order Serializers
# ---------------------------------------------------------------------------

class TernaryOrderSerializer(serializers.ModelSerializer):
    venue_name = serializers.CharField(source="venue.name", read_only=True, allow_null=True)
    service_name = serializers.CharField(source="service.name", read_only=True, allow_null=True)
    package_name = serializers.CharField(source="package.name", read_only=True, allow_null=True)
    locality = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()

    class Meta:
        model = TernaryOrder
        fields = "__all__"
        read_only_fields = ("order_id", "subtotal", "booking_type", "booking_entity", "status")

    def _location_info(self, obj):
        if not hasattr(obj, "_cached_location_info"):
            obj._cached_location_info = resolve_order_location_info(obj)
        return obj._cached_location_info

    def get_locality(self, obj):
        return self._location_info(obj)["locality"]

    def get_location(self, obj):
        return self._location_info(obj)["location"]


class TernaryOrderCreateSerializer(serializers.ModelSerializer):
    """Create a service line under a secondary booking period."""

    class Meta:
        model = TernaryOrder
        fields = (
            "venue", "service", "package", "client_address", "start_datetime",
            "end_datetime", "discount_amount", "premium_amount",
        )
        extra_kwargs = {"venue": {"required": False}, "service": {"required": False},
                        "client_address": {"required": False}}

    def validate(self, attrs):
        instance = self.instance
        start = attrs.get("start_datetime", instance.start_datetime if instance else None)
        end = attrs.get("end_datetime", instance.end_datetime if instance else None)
        if start and end and start >= end:
            raise serializers.ValidationError({"end_datetime": "End datetime must be after start datetime."})
        package = attrs.get("package", instance.package if instance else None)
        booking_type = package.package_type if package else None
        venue = attrs.get("venue", instance.venue if instance else None)
        address = attrs.get("client_address", instance.client_address if instance else None)
        if booking_type == BookingType.IN_HOUSE and not venue:
            raise serializers.ValidationError({"venue": "Venue is required for IN_HOUSE packages."})
        if booking_type == BookingType.OPD and not venue and not address:
            raise serializers.ValidationError("Either venue or client address is required for OPD packages.")
        if booking_type == BookingType.CLIENT_SIDE and not address:
            raise serializers.ValidationError({"client_address": "Client address is required for CLIENT_SIDE packages."})
        secondary = self.context.get("secondary_order")
        if secondary and start and end and (start < secondary.start_datetime or end > secondary.end_datetime):
            raise serializers.ValidationError({"start_datetime": "Service dates must fall within the secondary order range."})
        return attrs


class SecondaryOrderSerializer(serializers.ModelSerializer):
    ternary_orders = TernaryOrderSerializer(many=True, read_only=True)
    booking_service = serializers.ReadOnlyField()
    booking_package = serializers.ReadOnlyField()
    booking_venue = serializers.ReadOnlyField()
    service_name = serializers.CharField(source="service.name", read_only=True, allow_null=True)
    package_name = serializers.CharField(source="package.name", read_only=True, allow_null=True)
    venue_name = serializers.CharField(source="venue.name", read_only=True, allow_null=True)
    locality = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()

    class Meta:
        model = SecondaryOrder
        fields = "__all__"
        read_only_fields = ("order_id", "subtotal", "is_registration_fee")

    def _location_info(self, obj):
        if not hasattr(obj, "_cached_location_info"):
            primary = getattr(obj, "primary_order", None)
            obj._cached_location_info = resolve_order_location_info(
                obj,
                fallback_type=getattr(primary, "booking_type", None),
            )
        return obj._cached_location_info

    def get_locality(self, obj):
        return self._location_info(obj)["locality"]

    def get_location(self, obj):
        return self._location_info(obj)["location"]

    def validate(self, attrs):
        instance = self.instance
        primary = attrs.get("primary_order", instance.primary_order if instance else None)
        if primary is None:
            raise serializers.ValidationError({"primary_order": "A primary order is required."})
        if instance and primary.pk != instance.primary_order_id:
            raise serializers.ValidationError({"primary_order": "A period cannot be moved to another primary order."})
        if instance and instance.is_registration_fee and ({"start_datetime", "end_datetime"} & attrs.keys()):
            raise serializers.ValidationError("Registration-fee periods cannot be rescheduled.")

        start = attrs.get("start_datetime", instance.start_datetime if instance else None)
        end = attrs.get("end_datetime", instance.end_datetime if instance else None)
        if start and end:
            if start >= end and not (instance and instance.is_registration_fee):
                raise serializers.ValidationError({"end_datetime": "End datetime must be after start datetime."})
            if not (instance and instance.is_registration_fee) and primary.start_datetime and primary.end_datetime:
                if start < primary.start_datetime or end > primary.end_datetime:
                    raise serializers.ValidationError({"start_datetime": "The period must fall within its primary order dates."})
            overlap = SecondaryOrder.objects.filter(
                primary_order=primary,
                is_registration_fee=False,
                start_datetime__lt=end,
                end_datetime__gt=start,
            )
            if instance:
                overlap = overlap.exclude(pk=instance.pk)
            if overlap.exists() and not (instance and instance.is_registration_fee):
                raise serializers.ValidationError("This period overlaps an existing secondary order.")

        new_status = attrs.get("status")
        old_status = instance.status if instance else None
        if new_status and old_status and new_status != old_status and new_status not in MANUAL_STATUS_TRANSITIONS.get(old_status, ()):
            raise serializers.ValidationError({"status": f"Cannot change status from {old_status} to {new_status}."})
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        explicit_status = validated_data.get("status")
        if explicit_status and explicit_status != BookingStatus.LOBBY:
            validated_data["status_locked"] = True
        obj = SecondaryOrder(**validated_data)
        obj.save(skip_auto_status=bool(explicit_status))
        obj.recalculate_subtotal()
        return obj

    @transaction.atomic
    def update(self, instance, validated_data):
        explicit_status = validated_data.pop("status", None)
        for name, value in validated_data.items():
            setattr(instance, name, value)
        if explicit_status:
            instance.status = explicit_status
            instance.status_locked = True
        instance.save(skip_auto_status=bool(explicit_status))
        instance.recalculate_subtotal()
        return instance


class PrimaryOrderSerializer(serializers.ModelSerializer):
    patient = PatientMiniSerializer(read_only=True)
    user_email = serializers.CharField(source="user.email", read_only=True)
    venue = serializers.SerializerMethodField()
    venue_name = serializers.SerializerMethodField()
    service = serializers.SerializerMethodField()
    service_name = serializers.SerializerMethodField()
    package = serializers.SerializerMethodField()
    package_name = serializers.SerializerMethodField()
    client_address = serializers.SerializerMethodField()
    locality = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()
    secondary_orders_count = serializers.SerializerMethodField()

    def _representative_secondary(self, obj):
        if not hasattr(obj, "_serializer_representative_secondary"):
            obj._serializer_representative_secondary = next(
                (secondary for secondary in obj.secondary_orders.all() if not secondary.is_registration_fee),
                None,
            )
        return obj._serializer_representative_secondary

    def _location_info(self, obj):
        if not hasattr(obj, "_cached_location_info"):
            secondary = self._representative_secondary(obj)
            obj._cached_location_info = resolve_order_location_info(
                secondary,
                fallback_type=obj.booking_type,
            )
        return obj._cached_location_info

    def get_venue(self, obj):
        secondary = self._representative_secondary(obj)
        return secondary.venue_id if secondary else None

    def get_venue_name(self, obj):
        secondary = self._representative_secondary(obj)
        return secondary.venue.name if secondary and secondary.venue_id else None

    def get_service(self, obj):
        secondary = self._representative_secondary(obj)
        return secondary.service_id if secondary else None

    def get_service_name(self, obj):
        secondary = self._representative_secondary(obj)
        return secondary.service.name if secondary and secondary.service_id else None

    def get_package(self, obj):
        secondary = self._representative_secondary(obj)
        return secondary.package_id if secondary else None

    def get_package_name(self, obj):
        secondary = self._representative_secondary(obj)
        return secondary.package.name if secondary and secondary.package_id else None

    def get_client_address(self, obj):
        secondary = self._representative_secondary(obj)
        return secondary.client_address if secondary else None

    def get_locality(self, obj):
        return self._location_info(obj)["locality"]

    def get_location(self, obj):
        return self._location_info(obj)["location"]

    def get_secondary_orders_count(self, obj):
        return sum(1 for secondary in obj.secondary_orders.all() if not secondary.is_registration_fee)

    class Meta:
        model = PrimaryOrder
        fields = (
            "id", "order_id", "booking_entity", "booking_type",
            "status", "patient", "user", "user_email", "venue", "venue_name",
            "service", "service_name", "package", "package_name",
            "client_address", "locality", "location",
            "total_bill", "start_datetime", "end_datetime",
            "raw_dates", "auto_continue", "discount_amount", "premium_amount",
            "secondary_orders_count", "created_at", "updated_at",
        )
        read_only_fields = (
            "id", "order_id", "total_bill", "booking_entity", "booking_type",
            "created_at", "updated_at", "patient", "user",
            "user_email", "venue", "venue_name", "service", "service_name",
            "package", "package_name", "client_address",
            "locality", "location", "secondary_orders_count",
        )


class PrimaryOrderCreateSerializer(serializers.ModelSerializer):
    """Write serializer for creating the top-level patient booking."""

    package = serializers.PrimaryKeyRelatedField(queryset=Package.objects.all(), write_only=True)
    venue = serializers.PrimaryKeyRelatedField(queryset=Venue.objects.all(), required=False, allow_null=True, write_only=True)
    service = serializers.PrimaryKeyRelatedField(queryset=Service.objects.all(), required=False, allow_null=True, write_only=True)
    client_address = serializers.JSONField(required=False, allow_null=True, write_only=True)

    class Meta:
        model = PrimaryOrder
        fields = (
            "patient", "package", "venue", "service", "client_address", "notes", "start_datetime", "end_datetime", "raw_dates",
            "discount_amount", "premium_amount", "booking_type", "auto_continue",
        )
        extra_kwargs = {"start_datetime": {"required": False, "allow_null": True},
                        "end_datetime": {"required": False, "allow_null": True},
                        "raw_dates": {"required": False, "allow_null": True}}

    def validate(self, attrs):
        date_fields = {"start_datetime", "end_datetime", "raw_dates"}
        if self.instance:
            start = attrs.get("start_datetime", self.instance.start_datetime)
            end = attrs.get("end_datetime", self.instance.end_datetime)
            raw_dates = attrs.get("raw_dates", self.instance.raw_dates)
        else:
            start = attrs.get("start_datetime")
            end = attrs.get("end_datetime")
            raw_dates = attrs.get("raw_dates")
        if (not self.instance or (date_fields & attrs.keys())) and not raw_dates and (not start or not end):
            raise serializers.ValidationError("Provide raw_dates or both start_datetime and end_datetime.")
        if start and end and start >= end:
            raise serializers.ValidationError({"end_datetime": "End datetime must be after start datetime."})
        package = attrs.get("package")
        venue = attrs.get("venue")
        address = attrs.get("client_address")
        if self.instance:
            latest = self.instance.secondary_orders.filter(is_registration_fee=False).order_by("-end_datetime").first()
            package = package or (latest.package if latest else None)
            venue = venue if "venue" in attrs else (latest.venue if latest else None)
            address = address if "client_address" in attrs else (latest.client_address if latest else None)
        package_type = package.package_type if package else None
        if package_type == BookingType.IN_HOUSE and not venue:
            raise serializers.ValidationError({"venue": "Venue is required for IN_HOUSE packages."})
        if package_type == BookingType.OPD and not venue and not address:
            raise serializers.ValidationError("Either venue or client address is required for OPD packages.")
        if package_type == BookingType.CLIENT_SIDE and not address:
            raise serializers.ValidationError({"client_address": "Client address is required for CLIENT_SIDE packages."})
        return attrs


class PrimaryOrderUpdateSerializer(PrimaryOrderCreateSerializer):
    class Meta(PrimaryOrderCreateSerializer.Meta):
        extra_kwargs = {
            field: {"required": False, "allow_null": True}
            if field in {"start_datetime", "end_datetime", "raw_dates"}
            else {"required": False}
            for field in PrimaryOrderCreateSerializer.Meta.fields
            if field in {"patient", "notes", "start_datetime", "end_datetime", "raw_dates", "discount_amount", "premium_amount", "booking_type", "auto_continue"}
        }

    package = serializers.PrimaryKeyRelatedField(queryset=Package.objects.all(), write_only=True, required=False)


class MonthAvailabilityRequestSerializer(serializers.Serializer):
    patient_id = serializers.IntegerField(min_value=1)
    month = serializers.IntegerField(min_value=1, max_value=12)
    year = serializers.IntegerField(min_value=2000, max_value=2100)
    exclude_order_id = serializers.IntegerField(required=False, allow_null=True)

    def validate(self, attrs):
        try:
            first_day = datetime.date(attrs["year"], attrs["month"], 1)
        except ValueError:
            raise serializers.ValidationError("Invalid month/year combination.")
        today = timezone.localdate()
        if first_day < today.replace(year=today.year - 2):
            raise serializers.ValidationError("Cannot query availability more than 2 years in the past.")
        if first_day > today.replace(year=today.year + 5):
            raise serializers.ValidationError("Cannot query availability more than 5 years in the future.")
        return attrs


class TernaryOrderDetailSerializer(serializers.Serializer):
    ternary_order_id = serializers.IntegerField()
    order_id = serializers.CharField()
    start_datetime = serializers.DateTimeField()
    end_datetime = serializers.DateTimeField()
    status = serializers.CharField()
    service_name = serializers.CharField()
    package_name = serializers.CharField()
    venue_name = serializers.CharField(allow_null=True)
    booking_type = serializers.CharField(required=False, allow_null=True)
    locality = serializers.CharField(required=False, allow_null=True)
    location = serializers.CharField(required=False, allow_null=True)


class BookingDetailSerializer(serializers.Serializer):
    secondary_order_id = serializers.IntegerField()
    order_id = serializers.CharField()
    start_datetime = serializers.DateTimeField()
    end_datetime = serializers.DateTimeField()
    status = serializers.CharField()
    service_name = serializers.CharField(allow_null=True)
    package_name = serializers.CharField(allow_null=True)
    primary_order_id = serializers.CharField(allow_null=True)
    booking_type = serializers.CharField()
    locality = serializers.CharField(required=False, allow_null=True)
    location = serializers.CharField(required=False, allow_null=True)
    ternary_orders = TernaryOrderDetailSerializer(many=True)


class DayAvailabilitySerializer(serializers.Serializer):
    date = serializers.DateField()
    is_available = serializers.BooleanField()
    is_past = serializers.BooleanField()
    bookings = BookingDetailSerializer(many=True)


class MonthAvailabilityResponseSerializer(serializers.Serializer):
    patient_id = serializers.IntegerField()
    month = serializers.IntegerField()
    year = serializers.IntegerField()
    month_label = serializers.CharField()
    total_days = serializers.IntegerField()
    available_days = serializers.IntegerField()
    occupied_days = serializers.IntegerField()
    past_days = serializers.IntegerField()
    calendar = DayAvailabilitySerializer(many=True)


# ---------------------------------------------------------------------------
# Quotation Serializers
# ---------------------------------------------------------------------------

class QuoteTaxSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = QuoteTaxSettings
        fields = "__all__"


class QuoteLineSerializer(serializers.ModelSerializer):
    position = serializers.IntegerField(required=False, min_value=1)
    uom = serializers.ChoiceField(choices=Uom.choices, default=Uom.PCS)
    kind = serializers.ChoiceField(choices=QuoteLineKind.choices, default=QuoteLineKind.CUSTOM)

    class Meta:
        model = QuoteLine
        fields = [
            "id", "position", "kind", "item", "specification", "hsn_sac",
            "uom", "qty", "unit_price", "discount_percent", "lead_time",
            "gst_rate", "taxable_value", "cgst_amount", "sgst_amount",
            "igst_amount", "line_total",
        ]
        read_only_fields = [
            "id", "taxable_value", "cgst_amount", "sgst_amount",
            "igst_amount", "line_total",
        ]


class QuoteEventSerializer(serializers.ModelSerializer):
    actor_email = serializers.CharField(source="actor.email", read_only=True)

    class Meta:
        model = QuoteEvent
        fields = ["id", "kind", "detail", "actor_email", "at"]
        read_only_fields = ["id", "at"]


class QuoteSerializer(serializers.ModelSerializer):
    lines = QuoteLineSerializer(many=True, required=False)
    events = QuoteEventSerializer(many=True, read_only=True)
    number = serializers.CharField(max_length=30, required=False, allow_blank=True)
    valid_until = serializers.ReadOnlyField()
    state_tax_label = serializers.ReadOnlyField()
    patient_name = serializers.CharField(source="patient.get_full_name", read_only=True, default=None)
    company = serializers.CharField(max_length=200, required=False)
    buyer_email = serializers.EmailField(required=False)

    class Meta:
        model = Quote
        validators = []
        fields = [
            "id", "number", "revision", "status", "booking_entity",
            "venue", "service", "resource", "patient", "patient_name",
            "company", "attention", "address", "gstin", "state", "state_code",
            "buyer_email", "cc_emails", "bcc_emails", "ship_to", "your_ref",
            "quote_date", "valid_days", "valid_until", "notes", "terms",
            "supply_type", "state_tax_label", "place_of_supply_code",
            "seller_gstin", "seller_state_code", "seller_state_name",
            "subtotal", "discount_total", "freight", "packing", "charges_gst_rate",
            "taxable_amount", "cgst", "sgst", "igst", "round_off", "total",
            "accept_token", "sent_at", "accepted_at",
            "created_by", "created_by_email", "created_at",
            "lines", "events",
        ]
        read_only_fields = [
            "id", "revision", "status", "quote_date", "state_code",
            "supply_type", "place_of_supply_code", "seller_gstin",
            "seller_state_code", "seller_state_name", "subtotal",
            "discount_total", "taxable_amount", "cgst", "sgst", "igst",
            "round_off", "total", "accept_token", "sent_at", "accepted_at",
            "created_by", "created_by_email", "created_at",
        ]

    def to_representation(self, instance):
        if not instance.pk:
            fields = [f for f in self.fields.values() if f.field_name not in ["lines", "events"]]
            ret = {}
            for field in fields:
                try:
                    attribute = field.get_attribute(instance)
                    ret[field.field_name] = field.to_representation(attribute) if attribute is not None else None
                except Exception:
                    ret[field.field_name] = None
            ret["lines"] = []
            ret["events"] = []
            return ret
        return super().to_representation(instance)

    def validate(self, attrs):
        patient = attrs.get("patient", getattr(self.instance, "patient", None))
        if patient:
            if not attrs.get("company") and not getattr(self.instance, "company", ""):
                attrs["company"] = patient.get_full_name()
            if not attrs.get("buyer_email") and not getattr(self.instance, "buyer_email", ""):
                attrs["buyer_email"] = patient.email or "patient@example.com"
            if not attrs.get("address") and not getattr(self.instance, "address", ""):
                attrs["address"] = patient.address or ""
        if not attrs.get("company") and not getattr(self.instance, "company", ""):
            raise serializers.ValidationError({"company": "Company or patient name is required."})
        if not attrs.get("buyer_email") and not getattr(self.instance, "buyer_email", ""):
            raise serializers.ValidationError({"buyer_email": "Buyer or patient email is required."})
        return super().validate(attrs)

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        from .services import create_quote
        request = self.context.get("request")
        user = request.user if request and request.user.is_authenticated else None
        return create_quote(
            company=validated_data.pop("company"),
            buyer_email=validated_data.pop("buyer_email"),
            state=validated_data.pop("state", "Karnataka"),
            lines=lines_data,
            user=user,
            **validated_data,
        )

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, val in validated_data.items():
            setattr(instance, attr, val)
        instance.save()

        if lines_data is not None:
            instance.lines.all().delete()
            for idx, l in enumerate(lines_data, start=1):
                QuoteLine.objects.create(quote=instance, position=idx, **l)

        from .services import recalculate_quote
        recalculate_quote(instance)
        return instance


class SendEmailSerializer(serializers.Serializer):
    recipients = serializers.ListField(
        child=serializers.EmailField(),
        required=False,
        help_text="Optional test or override recipient list.",
    )


class SendInvoiceWhatsAppSerializer(serializers.Serializer):
    MAX_FILE_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB

    phone = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=20,
        help_text="Recipient mobile number (10-digit Indian mobile, optionally prefixed with 91 or +91).",
    )
    file = serializers.FileField(
        required=False,
        allow_empty_file=False,
        help_text="Invoice PDF file uploaded via Fast2SMS WhatsApp media API. Falls back to invoice.pdf if omitted.",
    )

    def validate_phone(self, value):
        digits = "".join(ch for ch in str(value) if ch.isdigit())
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        if len(digits) != 10:
            raise serializers.ValidationError("Enter a valid 10-digit Indian mobile number.")
        return digits

    def validate_file(self, value):
        name = (getattr(value, "name", "") or "").lower()
        content_type = (getattr(value, "content_type", "") or "").lower()
        if not (name.endswith(".pdf") or content_type == "application/pdf"):
            raise serializers.ValidationError("Only PDF files are supported for WhatsApp invoice delivery.")
        if getattr(value, "size", 0) > self.MAX_FILE_SIZE_BYTES:
            raise serializers.ValidationError("File size must not exceed 15 MB.")
        return value


# ---------------------------------------------------------------------------
# Invoice & Payment Serializers
# ---------------------------------------------------------------------------

def _format_resource_variant_label(variant):
    if variant is None:
        return None
    opts = variant.option_values if isinstance(variant.option_values, dict) else {}
    return " / ".join(str(v) for v in opts.values()) or None


class InvoiceItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceItem
        fields = [
            "id", "position", "line_type", "description", "hsn_sac",
            "specification", "quantity", "uom", "unit_price",
            "discount_percent", "lead_time", "gst_rate", "discount_amount",
            "taxable_value", "cgst_amount", "sgst_amount", "igst_amount", "amount",
        ]
        read_only_fields = [
            "id", "discount_amount", "taxable_value", "cgst_amount",
            "sgst_amount", "igst_amount", "amount",
        ]


class ResourceInvoiceItemSerializer(serializers.ModelSerializer):
    resource_name = serializers.CharField(source="resource.name", read_only=True, allow_null=True)
    resource_variant_label = serializers.SerializerMethodField()

    class Meta:
        model = InvoiceItem
        fields = [
            "id", "position", "line_type",
            "resource", "resource_name",
            "resource_variant", "resource_variant_label",
            "date",
            "description", "hsn_sac",
            "specification", "quantity", "uom", "unit_price",
            "discount_percent", "lead_time", "gst_rate", "discount_amount",
            "taxable_value", "cgst_amount", "sgst_amount", "igst_amount", "amount",
        ]
        read_only_fields = [
            "id", "discount_amount", "taxable_value", "cgst_amount",
            "sgst_amount", "igst_amount", "amount",
        ]

    def get_resource_variant_label(self, obj):
        return _format_resource_variant_label(obj.resource_variant)


class PatientResourceMappingSerializer(serializers.ModelSerializer):
    """Map a catalog Resource/ResourceVariant to a Patient on a specific date via InvoiceItem."""

    patient = serializers.PrimaryKeyRelatedField(
        queryset=Patient.objects.filter(is_deleted=False),
        source="invoice.patient",
        required=False,
    )
    patient_name = serializers.CharField(source="invoice.patient.get_full_name", read_only=True)
    invoice = serializers.PrimaryKeyRelatedField(read_only=True)
    invoice_number = serializers.CharField(source="invoice.invoice_number", read_only=True)
    invoice_status = serializers.CharField(source="invoice.status", read_only=True)
    resource = serializers.PrimaryKeyRelatedField(
        queryset=Resource.objects.filter(is_deleted=False),
        required=False,
    )
    resource_name = serializers.CharField(source="resource.name", read_only=True, allow_null=True)
    resource_variant = serializers.PrimaryKeyRelatedField(
        queryset=ResourceVariant.objects.all(),
        required=False,
        allow_null=True,
    )
    resource_variant_label = serializers.SerializerMethodField()
    date = serializers.DateField(required=False)
    quantity = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
    )
    uom = serializers.ChoiceField(choices=Uom.choices, required=False)
    unit_price = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
    )
    discount_percent = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0.00"),
        max_value=Decimal("100.00"),
        required=False,
    )
    gst_rate = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0.00"),
        max_value=Decimal("100.00"),
        required=False,
    )
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)
    specification = serializers.CharField(max_length=255, required=False, allow_blank=True)
    hsn_sac = serializers.CharField(max_length=8, required=False, allow_blank=True)
    lead_time = serializers.CharField(max_length=50, required=False, allow_blank=True)

    class Meta:
        model = InvoiceItem
        fields = [
            "id",
            "invoice",
            "invoice_number",
            "invoice_status",
            "position",
            "line_type",
            "patient",
            "patient_name",
            "date",
            "resource",
            "resource_name",
            "resource_variant",
            "resource_variant_label",
            "description",
            "specification",
            "hsn_sac",
            "lead_time",
            "quantity",
            "uom",
            "unit_price",
            "discount_percent",
            "gst_rate",
            "discount_amount",
            "taxable_value",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "amount",
        ]
        read_only_fields = [
            "id",
            "invoice",
            "invoice_number",
            "invoice_status",
            "position",
            "line_type",
            "discount_amount",
            "taxable_value",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "amount",
        ]

    def get_resource_variant_label(self, obj):
        return _format_resource_variant_label(obj.resource_variant)

    def validate(self, attrs):
        is_create = self.instance is None
        patient = attrs.get("invoice", {}).get("patient")
        if is_create and patient is None:
            raise serializers.ValidationError({"patient": "This field is required."})

        resource = attrs.get("resource", getattr(self.instance, "resource", None))
        if is_create and resource is None:
            raise serializers.ValidationError({"resource": "This field is required."})
        if resource is not None and ("resource" in attrs) and not resource.is_active:
            raise serializers.ValidationError({"resource": "Selected resource is inactive."})

        if "resource_variant" in attrs:
            variant = attrs["resource_variant"]
        elif not is_create and "resource" in attrs and attrs["resource"] != self.instance.resource:
            variant = None
            attrs["resource_variant"] = None
        else:
            variant = getattr(self.instance, "resource_variant", None)

        if variant is not None:
            if resource is None or variant.resource_id != resource.pk:
                raise serializers.ValidationError({
                    "resource_variant": "Selected resource variant does not belong to the specified resource."
                })
            if (is_create or "resource_variant" in attrs) and not variant.is_active:
                raise serializers.ValidationError({
                    "resource_variant": "Selected resource variant is inactive."
                })
        elif (is_create or "resource" in attrs or "resource_variant" in attrs) and resource is not None:
            effective_uom = attrs.get("uom", getattr(self.instance, "uom", Uom.PCS))
            has_explicit_price = "unit_price" in attrs and attrs["unit_price"] is not None
            if resource.has_variants and not has_explicit_price and effective_uom != Uom.DAY:
                raise serializers.ValidationError({
                    "resource_variant": "Please select a resource_variant for this resource or provide unit_price."
                })

        if is_create:
            attrs.setdefault("date", timezone.localdate())
            attrs.setdefault("quantity", Decimal("1.00"))
            attrs.setdefault("uom", Uom.PCS)
            attrs.setdefault("discount_percent", Decimal("0.00"))
            attrs.setdefault("gst_rate", Decimal("18.00"))

        return attrs

    def create(self, validated_data):
        from .services import BillingError, create_patient_resource_mapping

        invoice_data = validated_data.pop("invoice", {})
        patient = invoice_data["patient"]
        try:
            return create_patient_resource_mapping(
                patient=patient,
                mapping_date=validated_data["date"],
                resource=validated_data["resource"],
                resource_variant=validated_data.get("resource_variant"),
                quantity=validated_data["quantity"],
                uom=validated_data["uom"],
                unit_price=validated_data.get("unit_price"),
                discount_percent=validated_data.get("discount_percent", Decimal("0.00")),
                gst_rate=validated_data.get("gst_rate", Decimal("18.00")),
                hsn_sac=validated_data.get("hsn_sac", ""),
                specification=validated_data.get("specification", ""),
                description=validated_data.get("description", ""),
                lead_time=validated_data.get("lead_time", ""),
            )
        except BillingError as exc:
            raise serializers.ValidationError({"detail": str(exc)})

    def update(self, instance, validated_data):
        from .services import BillingError, update_patient_resource_mapping

        invoice_data = validated_data.pop("invoice", {})
        updates = dict(validated_data)
        if "patient" in invoice_data:
            updates["patient"] = invoice_data["patient"]
        try:
            return update_patient_resource_mapping(instance, **updates)
        except BillingError as exc:
            raise serializers.ValidationError({"detail": str(exc)})

class DailyPatientResourceImportSerializer(serializers.Serializer):
    date = serializers.DateField()
    patient_id = serializers.IntegerField(min_value=1)
    patient_name = serializers.CharField(max_length=255)
    resource_name = serializers.CharField(max_length=200)
    variant = serializers.IntegerField(min_value=1, allow_null=True, required=False)
    quantity = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))

    def validate(self, attrs):
        patient = Patient.objects.filter(pk=attrs["patient_id"], is_deleted=False).first()
        if patient is None:
            raise serializers.ValidationError({"patient_id": "Patient not found."})
        if " ".join(patient.get_full_name().split()).casefold() != " ".join(attrs["patient_name"].split()).casefold():
            raise serializers.ValidationError({"patient_name": "Name does not match the patient ID."})
        resources = list(Resource.objects.filter(
            name__iexact=attrs["resource_name"], is_deleted=False, is_active=True
        )[:2])
        if len(resources) != 1:
            raise serializers.ValidationError({
                "resource_name": "Resource not found." if not resources else "Resource name is ambiguous."
            })
        mapping = PatientResourceMappingSerializer(data={
            "patient": patient.pk,
            "resource": resources[0].pk,
            "resource_variant": attrs.get("variant"),
            "date": attrs["date"],
            "quantity": attrs["quantity"],
        })
        mapping.is_valid(raise_exception=True)
        return mapping.validated_data

    def create(self, validated_data):
        return PatientResourceMappingSerializer().create(dict(validated_data))


class PaymentSerializer(serializers.ModelSerializer):
    """Serializer for Payment model"""
    patient_name = serializers.CharField(
        source="patient.get_full_name",
        read_only=True,
        default=None
    )
    patient_phone_number = serializers.CharField(
        source="patient.phone",
        read_only=True,
        default=None
    )
    is_mapped = serializers.SerializerMethodField(read_only=True)
    invoice_status = serializers.CharField(
        source="invoice.status",
        read_only=True
    )
    total_amount = serializers.DecimalField(
        source="invoice.total_amount",
        read_only=True,
        max_digits=10,
        decimal_places=2
    )
    remaining_amount = serializers.DecimalField(
            source="invoice.remaining_amount",
            read_only=True,
            max_digits=10,
            decimal_places=2
        )
    booking_type = serializers.SerializerMethodField()
    locality = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()

    class Meta:
        model = Payment
        fields = '__all__'
        read_only_fields = ['id', 'reference','created_at','updated_at',]

    def _location_info(self, obj):
        if not hasattr(obj, "_cached_location_info"):
            obj._cached_location_info = resolve_invoice_location_info(obj.invoice)
        return obj._cached_location_info

    def get_booking_type(self, obj):
        return self._location_info(obj)["booking_type"]

    def get_locality(self, obj):
        return self._location_info(obj)["locality"]

    def get_location(self, obj):
        return self._location_info(obj)["location"]

    def get_is_mapped(self, obj):
        return True if obj.patient and obj.invoice else False

class PaymentCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating payments"""

    class Meta:
        model = Payment
        fields = [
            'amount',
            'method',
            'reference',
            'paid_date',
            'mapping_status',
            'is_verified',
        ]

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError(
                "Payment amount must be greater than zero."
            )
        return value

class InvoiceSerializer(serializers.ModelSerializer):
    """
    Unified serializer for Invoice list and detail views.
    'booking' now refers to a PrimaryOrder.
    """

    payments = PaymentSerializer(many=True, read_only=True)
    booking = serializers.SerializerMethodField(read_only=True)
    items = InvoiceItemSerializer(many=True, required=False)
    booking_type = serializers.SerializerMethodField()
    locality = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()

    class Meta:
        model = Invoice
        fields = [
            'id',
            'invoice_number',
            'period_start',
            'period_end',
            'subtotal',
            'discount_amount',
            'premium_amount',
            'tax_amount',
            'total_amount',
            'paid_amount',
            'remaining_amount',
            'status',
            'due_date',
            'issue_date',
            'created_at',
            'updated_at',
            'invoice_type_tag', 'booking_entity', 'venue', 'service', 'resource',
            'quote', 'secondary_order', 'ternary_order', 'parent_invoice',
            'patient', 'user', 'customer_name', 'attention', 'address',
            'buyer_email', 'cc_emails', 'bcc_emails', 'gstin', 'state',
            'state_code', 'is_interstate', 'ship_to', 'your_ref', 'issuer',
            'due_days', 'currency', 'taxable_amount',
            'cgst_amount', 'sgst_amount', 'igst_amount', 'round_off',
            'amount_received', 'terms', 'notes', 'pdf', 'sent_at', 'items',
            'booking_type', 'locality', 'location',
            'booking',
            'payments',
        ]
        read_only_fields = [
            'id',
            'invoice_number',
            'total_amount',
            'remaining_amount',
            'paid_amount',
            'amount_received',
            'state_code', 'is_interstate', 'taxable_amount', 'cgst_amount',
            'sgst_amount', 'igst_amount', 'round_off', 'sent_at',
        ]

    def create(self, validated_data):
        items_data = validated_data.pop("items", [])
        from .services import save_invoice
        return save_invoice(Invoice(**validated_data), items_data)

    def update(self, instance, validated_data):
        items_data = validated_data.pop("items", None)
        discount_amount_updated = "discount_amount" in validated_data
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        from .services import save_invoice
        return save_invoice(
            instance,
            items_data,
            discount_amount_updated=discount_amount_updated,
        )

    def validate_discount_amount(self, value):
        if value < 0:
            raise serializers.ValidationError("Discount amount cannot be negative.")
        return value

    def validate_premium_amount(self, value):
        if value < 0:
            raise serializers.ValidationError("Premium amount cannot be negative.")
        return value

    def validate_tax_amount(self, value):
        if value < 0:
            raise serializers.ValidationError("Tax amount cannot be negative.")
        return value
    
    def _location_info(self, obj):
        if not hasattr(obj, "_cached_location_info"):
            obj._cached_location_info = resolve_invoice_location_info(obj)
        return obj._cached_location_info

    def get_booking_type(self, obj):
        return self._location_info(obj)["booking_type"]

    def get_locality(self, obj):
        return self._location_info(obj)["locality"]

    def get_location(self, obj):
        return self._location_info(obj)["location"]

    def get_booking(self, obj):
        """Extract booking details from secondary or ternary order."""
        secondary = obj.secondary_order
        ternary = obj.ternary_order

        if not secondary and not ternary:
            return None

        if secondary:
            venue = secondary.venue or obj.venue
            loc_info = resolve_order_location_info(
                secondary,
                fallback_venue=obj.venue,
                fallback_type=secondary.primary_order.booking_type if secondary.primary_order else None,
            )
            return {
                "order_id": secondary.order_id,
                "venue": venue.name if venue else None,
                "locality": loc_info["locality"],
                "location": loc_info["location"],
                "service": secondary.booking_service,
                "package": secondary.booking_package,
                "booking_type": loc_info["booking_type"],
                "address": resolve_invoice_address(secondary, venue),
            }

        secondary = ternary.secondary_order
        booking_obj = secondary.primary_order if secondary else None
        if not booking_obj:
            return None

        venue = ternary.venue or obj.venue
        loc_info = resolve_order_location_info(ternary, fallback_venue=obj.venue)
        return {
            "order_id": ternary.order_id,
            "venue": venue.name if venue else None,
            "locality": loc_info["locality"],
            "location": loc_info["location"],
            "service": ternary.booking_service,
            "package": ternary.booking_package,
            "booking_type": loc_info["booking_type"],
            "address": resolve_invoice_address(ternary, venue),
        }
    
class InvoiceSummarySerializer(serializers.Serializer):
    """Serializer for invoice summary / statistics"""

    generated_invoices    = serializers.IntegerField()
    total_amount          = serializers.DecimalField(max_digits=12, decimal_places=2)
    paid_amount           = serializers.DecimalField(max_digits=12, decimal_places=2)
    remaining_amount      = serializers.DecimalField(max_digits=12, decimal_places=2)
    unpaid_count          = serializers.IntegerField()
    partially_paid_count  = serializers.IntegerField()
    paid_count            = serializers.IntegerField()
    overdue_count         = serializers.IntegerField()


class ResourceInvoiceSerializer(serializers.ModelSerializer):
    """Serializer for standalone monthly/aggregate resource-based invoices."""

    patient_name = serializers.CharField(source="patient.get_full_name", read_only=True, allow_null=True)
    items = ResourceInvoiceItemSerializer(many=True, read_only=True)
    payments = PaymentSerializer(many=True, read_only=True)
    aggregated_items = serializers.SerializerMethodField()

    class Meta:
        model = Invoice
        fields = [
            "id",
            "invoice_number",
            "status",
            "invoice_type_tag",
            "booking_entity",
            "patient",
            "patient_name",
            "user",
            "customer_name",
            "attention",
            "address",
            "buyer_email",
            "gstin",
            "state",
            "state_code",
            "is_interstate",
            "issue_date",
            "due_days",
            "due_date",
            "period_start",
            "period_end",
            "currency",
            "subtotal",
            "discount_amount",
            "taxable_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "tax_amount",
            "round_off",
            "total_amount",
            "paid_amount",
            "remaining_amount",
            "terms",
            "notes",
            "created_at",
            "updated_at",
            "items",
            "aggregated_items",
            "payments",
        ]
        read_only_fields = fields

    def get_aggregated_items(self, obj):
        from .services import aggregate_resource_invoice_items
        return aggregate_resource_invoice_items(obj)

class InvoiceDropdownSerializer(serializers.ModelSerializer):
    patient_name = serializers.CharField(source="patient.get_full_name",read_only=True)

    class Meta:
        model = Invoice
        fields = [
            'id',
            'invoice_number',
            'patient',
            'patient_name',
            'period_start',
            'period_end',
            'total_amount',
            

        ]
        
class SecondaryBulkActionSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.IntegerField(),
        min_length=1,
        error_messages={"min_length": "At least one id is required."}
    )
    action = serializers.ChoiceField(choices=list(("APPROVE","REJECT","HOLD")))
    
    reason = serializers.CharField(
        required=False,
        max_length=500
    )
    notify_customer = serializers.BooleanField(
        required=False,
        default=True,
        help_text="Whether to notify customer of Action"
    )
