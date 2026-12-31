import json

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.http import QueryDict
from rest_framework import serializers

from apps.billing.models import Location
from apps.billing.utils import resolve_venue_location_info
from .constants import ALLOWED_PHOTO_EXTENSIONS, MAX_PHOTO_SIZE_BYTES, EntityType
from .models import Photos, Resource, ResourceVariant, Service, Venue, VenueStock, ResourceCategory, Vendor, StockReceipt

User = get_user_model()


class PhotosSerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = Photos
        fields = [
            "id",
            "image",
            "image_url",
            "is_primary",
            "uploaded_at",
            "content_type",
            "object_id",
        ]
        read_only_fields = ["id", "uploaded_at"]

    def get_image_url(self, obj):
        if obj.image:
            request = self.context.get("request")
            if request:
                return request.build_absolute_uri(obj.image.url)
            return obj.image.url
        return None


class UserMiniSerializer(serializers.ModelSerializer):
    primary_role = serializers.CharField(read_only=True)

    class Meta:
        model = User
        fields = ["id", "first_name", "last_name", "email", "mobile_number", "primary_role"]


class LocationMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Location
        fields = [
            "id",
            "building_name",
            "address_line1",
            "address_line2",
            "locality",
            "city",
            "state",
            "postal_code",
            "location_type",
        ]


class VenueSerializer(serializers.ModelSerializer):
    photos = PhotosSerializer(many=True, read_only=True)
    manager = UserMiniSerializer(many=True, read_only=True)
    staff = UserMiniSerializer(many=True, read_only=True)
    location = LocationMiniSerializer(read_only=True)
    occupancy_types = serializers.JSONField(required=False)

    # Flat write-only fields for location creation/update
    location_type = serializers.CharField(write_only=True, required=False, default="OPD")
    building_name = serializers.CharField(write_only=True, required=False, default="")
    address_line1 = serializers.CharField(write_only=True, required=False, default="")
    address_line2 = serializers.CharField(write_only=True, required=False, allow_blank=True, default="")
    locality = serializers.CharField(write_only=True, required=False, allow_blank=True, default="")
    city = serializers.CharField(write_only=True, required=False, default="")
    state = serializers.CharField(write_only=True, required=False, default="")
    postal_code = serializers.CharField(write_only=True, required=False, default="")

    class Meta:
        model = Venue
        fields = [
            "id",
            "manager",
            "staff",
            "name",
            "description",
            "contact",
            "website",
            "capacity",
            "rooms",
            "floors",
            "amenities",
            "occupancy_types",
            "is_active",
            "is_deleted",
            "created_at",
            "updated_at",
            "photos",
            "logo",
            "location",
            "location_type",
            "building_name",
            "address_line1",
            "address_line2",
            "locality",
            "city",
            "state",
            "postal_code",
        ]
        read_only_fields = ["id", "is_deleted", "created_at", "updated_at"]

    def to_internal_value(self, data):
        if isinstance(data, QueryDict) and "occupancy_types" in data:
            raw = data.get("occupancy_types")
            if isinstance(raw, str) and raw.strip() == "":
                data = data.copy()
                data["occupancy_types"] = "[]"
        return super().to_internal_value(data)

    def validate_occupancy_types(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("occupancy_types must be a list of objects.")

        seen = set()
        normalized = []
        for entry in value:
            if not isinstance(entry, dict) or len(entry) != 1:
                raise serializers.ValidationError(
                    "Each occupancy_types entry must be an object with a single occupancy type key, "
                    'e.g. {"SINGLE": 100}.'
                )
            occ_type, availability = next(iter(entry.items()))
            if occ_type not in Venue.OCCUPANCY_TYPES:
                raise serializers.ValidationError(
                    f"Invalid occupancy type '{occ_type}'. Allowed: {', '.join(Venue.OCCUPANCY_TYPES)}."
                )
            if occ_type in seen:
                raise serializers.ValidationError(
                    f"Duplicate occupancy type '{occ_type}' is not allowed."
                )
            if isinstance(availability, bool) or not isinstance(availability, int) or availability < 0:
                raise serializers.ValidationError(
                    f"Availability for '{occ_type}' must be a non-negative integer."
                )
            seen.add(occ_type)
            normalized.append({occ_type: availability})

        return normalized

    @transaction.atomic
    def create(self, validated_data):
        request = self.context.get("request")
        photos_data = request.FILES.getlist("photos") if request else []
        logo = request.FILES.get("logo") if request else None

        has_location_data = any(
            validated_data.get(k)
            for k in ["building_name", "address_line1", "locality", "city", "state", "postal_code"]
        )

        location = None
        if has_location_data:
            location_dict = {
                "building_name": validated_data.pop("building_name", "") or "",
                "address_line1": validated_data.pop("address_line1", "") or "",
                "address_line2": validated_data.pop("address_line2", "") or "",
                "locality": validated_data.pop("locality", "") or "",
                "city": validated_data.pop("city", "") or "",
                "state": validated_data.pop("state", "") or "",
                "postal_code": validated_data.pop("postal_code", "") or "",
                "location_type": validated_data.pop("location_type", "OPD") or "OPD",
                "user": request.user if request and request.user.is_authenticated else None,
            }
            location = Location.objects.create(**location_dict)
        else:
            for k in [
                "building_name", "address_line1", "address_line2",
                "locality", "city", "state", "postal_code", "location_type"
            ]:
                validated_data.pop(k, None)

        if logo:
            validated_data["logo"] = logo

        venue = Venue.objects.create(location=location, **validated_data)

        if photos_data:
            ct = ContentType.objects.get_for_model(Venue)
            Photos.objects.bulk_create([
                Photos(
                    image=img,
                    is_primary=(idx == 0),
                    content_type=ct,
                    object_id=venue.id,
                )
                for idx, img in enumerate(photos_data)
            ])

        return venue

    @transaction.atomic
    def update(self, instance, validated_data):
        request = self.context.get("request")
        photos_data = request.FILES.getlist("photos") if request else []
        logo = request.FILES.get("logo") if request else None

        loc_keys = [
            "building_name", "address_line1", "address_line2",
            "locality", "city", "state", "postal_code", "location_type"
        ]
        has_loc_update = any(k in validated_data for k in loc_keys)

        if has_loc_update:
            if instance.location is None:
                instance.location = Location.objects.create(
                    building_name=validated_data.pop("building_name", "") or "",
                    address_line1=validated_data.pop("address_line1", "") or "",
                    address_line2=validated_data.pop("address_line2", "") or "",
                    locality=validated_data.pop("locality", "") or "",
                    city=validated_data.pop("city", "") or "",
                    state=validated_data.pop("state", "") or "",
                    postal_code=validated_data.pop("postal_code", "") or "",
                    location_type=validated_data.pop("location_type", "OPD") or "OPD",
                    user=request.user if request and request.user.is_authenticated else None,
                )
            else:
                for k in loc_keys:
                    if k in validated_data:
                        setattr(instance.location, k, validated_data.pop(k))
                instance.location.save()
        else:
            for k in loc_keys:
                validated_data.pop(k, None)

        if logo:
            instance.logo = logo

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if photos_data:
            ct = ContentType.objects.get_for_model(Venue)
            Photos.objects.bulk_create([
                Photos(
                    image=img,
                    is_primary=False,
                    content_type=ct,
                    object_id=instance.id,
                )
                for img in photos_data
            ])

        return instance


class VenueDropdownSerializer(serializers.ModelSerializer):
    locality = serializers.CharField(read_only=True, source="location.locality", allow_null=True)
    city = serializers.CharField(read_only=True, source="location.city", allow_null=True)
    booking_type = serializers.CharField(read_only=True, source="location.location_type", allow_null=True)

    class Meta:
        model = Venue
        fields = ["id", "name", "locality", "city", "booking_type", "capacity", "occupancy_types"]


def _resolve_service_location(service_obj):
    venues = list(service_obj.venue.all()) if service_obj.pk else []
    for venue in venues:
        if getattr(venue, "location", None):
            return resolve_venue_location_info(venue, booking_type=service_obj.service_type)
    return {
        "booking_type": service_obj.service_type,
        "locality": None,
        "location": service_obj.address or None,
    }


class ServiceSerializer(serializers.ModelSerializer):
    photos = PhotosSerializer(many=True, read_only=True)
    manager = UserMiniSerializer(many=True, read_only=True)
    staff = UserMiniSerializer(many=True, read_only=True)
    booking_type = serializers.CharField(source="service_type", read_only=True)
    locality = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()

    class Meta:
        model = Service
        fields = [
            "id",
            "manager",
            "staff",
            "venue",
            "name",
            "service_type",
            "booking_type",
            "locality",
            "location",
            "description",
            "address",
            "city",
            "contact",
            "website",
            "tags",
            "quick_info",
            "is_active",
            "is_deleted",
            "created_at",
            "updated_at",
            "photos",
            "logo",
        ]
        read_only_fields = ["id", "is_deleted", "created_at", "updated_at"]

    def to_internal_value(self, data):
        if hasattr(data, "get") and "booking_type" in data and "service_type" not in data:
            mutable = data.copy()
            mutable["service_type"] = data["booking_type"]
            data = mutable
        return super().to_internal_value(data)

    def _location_info(self, obj):
        if not hasattr(obj, "_cached_location_info"):
            obj._cached_location_info = _resolve_service_location(obj)
        return obj._cached_location_info

    def get_locality(self, obj):
        return self._location_info(obj)["locality"]

    def get_location(self, obj):
        return self._location_info(obj)["location"]

    @transaction.atomic
    def create(self, validated_data):
        request = self.context.get("request")
        photos_data = request.FILES.getlist("photos") if request else []
        logo = request.FILES.get("logo") if request else None

        if logo:
            validated_data["logo"] = logo

        venues = validated_data.pop("venue", None)
        service = Service.objects.create(**validated_data)

        if venues:
            service.venue.set(venues)

        if photos_data:
            ct = ContentType.objects.get_for_model(Service)
            Photos.objects.bulk_create([
                Photos(
                    image=img,
                    is_primary=(idx == 0),
                    content_type=ct,
                    object_id=service.id,
                )
                for idx, img in enumerate(photos_data)
            ])

        return service

    @transaction.atomic
    def update(self, instance, validated_data):
        request = self.context.get("request")
        photos_data = request.FILES.getlist("photos") if request else []
        logo = request.FILES.get("logo") if request else None

        if logo:
            instance.logo = logo

        venues = validated_data.pop("venue", None)
        instance = super().update(instance, validated_data)

        if venues is not None:
            instance.venue.set(venues)

        if photos_data:
            ct = ContentType.objects.get_for_model(Service)
            Photos.objects.bulk_create([
                Photos(
                    image=img,
                    is_primary=False,
                    content_type=ct,
                    object_id=instance.id,
                )
                for img in photos_data
            ])

        return instance


class ServiceDropdownSerializer(serializers.ModelSerializer):
    venue = VenueDropdownSerializer(many=True, read_only=True)
    booking_type = serializers.CharField(source="service_type", read_only=True)
    locality = serializers.SerializerMethodField()

    class Meta:
        model = Service
        fields = ["id", "name", "service_type", "booking_type", "locality", "city", "venue"]

    def get_locality(self, obj):
        return _resolve_service_location(obj)["locality"]


class _BaseResourceVariantSerializer(serializers.ModelSerializer):
    """Shared validation for standalone and nested resource variant serializers."""

    total_quantity = serializers.IntegerField(read_only=True)
    available_quantity = serializers.IntegerField(read_only=True)

    def validate(self, attrs):
        if self.instance is None and not attrs.get("id"):
            errors = {}
            for field in ("name", "sku"):
                if not attrs.get(field):
                    errors[field] = "This field is required."
            if errors:
                raise serializers.ValidationError(errors)
        return attrs

    def validate_option_values(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("option_values must be a JSON object.")
        return value if value is not None else {}

    def validate_price(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Price cannot be negative.")
        return value

    def validate_compare_at_price(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Compare at price cannot be negative.")
        return value


class ResourceVariantInlineSerializer(_BaseResourceVariantSerializer):
    id = serializers.IntegerField(required=False)

    class Meta:
        model = ResourceVariant
        fields = [
            "id",
            "option_values",
            "name",
            "sku",
            "price",
            "compare_at_price",
            "total_quantity",
            "available_quantity",
            "is_active",
        ]


class ResourceVariantSerializer(_BaseResourceVariantSerializer):
    resource = serializers.PrimaryKeyRelatedField(
        queryset=Resource.objects.filter(is_deleted=False),
        required=False,
    )
    resource_name = serializers.CharField(read_only=True, source="resource.name")

    class Meta:
        model = ResourceVariant
        fields = [
            "id",
            "resource",
            "resource_name",
            "option_values",
            "name",
            "sku",
            "price",
            "compare_at_price",
            "total_quantity",
            "available_quantity",
            "is_active",
        ]
        read_only_fields = ["id"]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        parent_resource = self.context.get("parent_resource")
        if parent_resource is not None:
            if "resource" in attrs and attrs["resource"].pk != parent_resource.pk:
                raise serializers.ValidationError({
                    "resource": "Resource in payload does not match URL resource."
                })
            attrs["resource"] = parent_resource
        elif self.instance is None and "resource" not in attrs:
            raise serializers.ValidationError({"resource": "This field is required."})
        return attrs


class ResourceSerializer(serializers.ModelSerializer):
    categoryId = serializers.PrimaryKeyRelatedField(
        source="category_ref", queryset=ResourceCategory.objects.all(), required=False, allow_null=True,
    )
    reorderLevel = serializers.IntegerField(source="reorder_level", min_value=0, required=False)
    total_quantity = serializers.IntegerField(read_only=True)
    available_quantity = serializers.IntegerField(read_only=True)

    photos = PhotosSerializer(many=True, read_only=True)
    variants = ResourceVariantInlineSerializer(many=True, required=False)
    has_variants = serializers.BooleanField(read_only=True)
    venues = serializers.SerializerMethodField()
    price_trend = serializers.SerializerMethodField()
    service_name = serializers.CharField(read_only=True, source="service.name", allow_null=True)

    class Meta:
        model = Resource
        fields = [
            "id",
            "name",
            "brand",
            "category",
            "categoryId",
            "reorderLevel",
            "address",
            "description",
            "total_quantity",
            "available_quantity",
            "rent_price_per_unit_per_day",
            "tags",
            "has_variants",
            "variants",
            "is_active",
            "is_deleted",
            "venues",
            "price_trend",
            "service",
            "service_name",
            "created_at",
            "updated_at",
            "photos",
        ]
        read_only_fields = ["id", "has_variants", "is_deleted", "created_at", "updated_at"]

    def get_price_trend(self, obj):
        from .price_trends import resource_price_trend
        return resource_price_trend(obj)

    def get_venues(self, obj):
        # A venue may have multiple stock rows for variants or locations.
        venues = {venue.pk: venue for venue in obj.venues.all()}
        return VenueDropdownSerializer(list(venues.values()), many=True, context=self.context).data

    def to_internal_value(self, data):
        if isinstance(data, QueryDict):
            data = {k: (v[0] if len(v) == 1 else v) for k, v in data.lists()}
        elif hasattr(data, "copy") and isinstance(data.get("variants"), str):
            data = data.copy()

        if isinstance(data, dict) and isinstance(data.get("variants"), str):
            raw_variants = data["variants"].strip()
            if raw_variants:
                try:
                    data["variants"] = json.loads(raw_variants)
                except json.JSONDecodeError as exc:
                    raise serializers.ValidationError({"variants": f"Invalid JSON: {exc}"})
            else:
                data.pop("variants", None)

        return super().to_internal_value(data)

    def validate_rent_price_per_unit_per_day(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Rent price cannot be negative.")
        return value

    def validate(self, attrs):
        if self.instance is None and not attrs.get("category_ref"):
            raise serializers.ValidationError({"categoryId": "This field is required."})
        return attrs

    def _attach_photos(self, resource, photos_data, *, mark_first_primary):
        if not photos_data:
            return
        ct = ContentType.objects.get_for_model(Resource)
        Photos.objects.bulk_create([
            Photos(
                image=img,
                is_primary=(mark_first_primary and idx == 0),
                content_type=ct,
                object_id=resource.id,
            )
            for idx, img in enumerate(photos_data)
        ])

    def _sync_variants(self, resource, variants_data):
        existing_by_id = {v.id: v for v in resource.variants.all()}
        keep_ids = set()
        to_create = []
        for item in variants_data:
            item_data = dict(item)
            variant_id = item_data.pop("id", None)
            if variant_id is not None:
                if variant_id not in existing_by_id:
                    raise serializers.ValidationError({
                        "variants": f"Variant id {variant_id} does not belong to this resource."
                    })
                variant = existing_by_id[variant_id]
                for attr, value in item_data.items():
                    setattr(variant, attr, value)
                variant.save()
                keep_ids.add(variant_id)
            else:
                to_create.append(ResourceVariant(resource=resource, **item_data))

        resource.variants.exclude(id__in=keep_ids).delete()
        if to_create:
            ResourceVariant.objects.bulk_create(to_create)

    @transaction.atomic
    def create(self, validated_data):
        request = self.context.get("request")
        photos_data = request.FILES.getlist("photos") if request else []
        variants_data = validated_data.pop("variants", None)

        if validated_data.get("category_ref"):
            validated_data["category"] = validated_data["category_ref"].name
        resource = Resource.objects.create(**validated_data)

        if variants_data:
            ResourceVariant.objects.bulk_create([
                ResourceVariant(
                    resource=resource,
                    **{k: v for k, v in variant.items() if k != "id"},
                )
                for variant in variants_data
            ])

        self._attach_photos(resource, photos_data, mark_first_primary=True)
        return resource

    @transaction.atomic
    def update(self, instance, validated_data):
        request = self.context.get("request")
        photos_data = request.FILES.getlist("photos") if request else []
        variants_data = validated_data.pop("variants", None)

        if validated_data.get("category_ref"):
            validated_data["category"] = validated_data["category_ref"].name
        instance = super().update(instance, validated_data)

        if variants_data is not None:
            self._sync_variants(instance, variants_data)

        self._attach_photos(instance, photos_data, mark_first_primary=False)
        return instance


class ResourceDropdownSerializer(serializers.ModelSerializer):
    total_quantity = serializers.IntegerField(read_only=True)
    available_quantity = serializers.IntegerField(read_only=True)

    has_variants = serializers.BooleanField(read_only=True)
    variants = ResourceVariantInlineSerializer(many=True, read_only=True)

    class Meta:
        model = Resource
        fields = [
            "id",
            "name",
            "brand",
            "category",
            "available_quantity",
            "rent_price_per_unit_per_day",
            "has_variants",
            "variants",
        ]


class PhotoUploadSerializer(serializers.Serializer):
    entity_type = serializers.ChoiceField(choices=EntityType.choices)
    object_id = serializers.IntegerField(min_value=1)
    image = serializers.ImageField(required=True)
    is_primary = serializers.BooleanField(default=False)

    def validate_image(self, file_obj):
        ext = file_obj.name.split(".")[-1].lower()
        if ext not in ALLOWED_PHOTO_EXTENSIONS:
            raise serializers.ValidationError(
                f"Unsupported image extension '{ext}'. Allowed: {', '.join(sorted(ALLOWED_PHOTO_EXTENSIONS))}."
            )
        if file_obj.size > MAX_PHOTO_SIZE_BYTES:
            raise serializers.ValidationError("Image file size exceeds the 10 MB limit.")
        return file_obj


class EntityAssignUsersSerializer(serializers.Serializer):
    entity_id = serializers.IntegerField(min_value=1)
    employee_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
    )


class ResourceBulkImportSerializer(serializers.Serializer):
    file = serializers.FileField()
    venue = serializers.PrimaryKeyRelatedField(
        queryset=Venue.objects.filter(is_deleted=False),
        required=False,
        allow_null=True,
    )
    service = serializers.PrimaryKeyRelatedField(
        queryset=Service.objects.filter(is_deleted=False),
        required=False,
        allow_null=True,
    )
    category = serializers.CharField(
        max_length=120,
        required=False,
        default="Consumables",
        allow_blank=True,
    )
    import_usage = serializers.BooleanField(required=False, default=True)
    dry_run = serializers.BooleanField(required=False, default=False)

    def validate_file(self, value):
        if not value.name.lower().endswith((".xlsx", ".xlsm")):
            raise serializers.ValidationError("Upload an .xlsx or .xlsm workbook.")
        if value.size > 10 * 1024 * 1024:
            raise serializers.ValidationError("File must be no larger than 10 MB.")
        return value


class VenueStockSerializer(serializers.ModelSerializer):
    resource_id = serializers.PrimaryKeyRelatedField(source="resource", queryset=Resource.objects.all())
    venue_id = serializers.PrimaryKeyRelatedField(source="venue", queryset=Venue.objects.all(), write_only=True, allow_null=True, required=False)
    variant_id = serializers.PrimaryKeyRelatedField(
        source="variant", queryset=ResourceVariant.objects.all(), allow_null=True, required=False,
    )
    resource_name = serializers.CharField(source="resource.name", read_only=True)
    venue_name = serializers.CharField(source="venue.name", read_only=True, allow_null=True)
    available_quantity = serializers.IntegerField(read_only=True)
    status = serializers.CharField(read_only=True)

    class Meta:
        model = VenueStock
        fields = [
            "id", "resource_id", "resource_name", "venue_id", "venue_name", "variant_id",
            "storage_location", "physical_quantity", "allocated_quantity",
            "available_quantity", "status",
        ]
        read_only_fields = ["id"]

    def validate(self, attrs):
        instance = self.instance
        resource = attrs.get("resource", getattr(instance, "resource", None))
        venue = attrs.get("venue", getattr(instance, "venue", None))
        variant = attrs.get("variant", getattr(instance, "variant", None))
        physical = attrs.get("physical_quantity", getattr(instance, "physical_quantity", 0))
        allocated = attrs.get("allocated_quantity", getattr(instance, "allocated_quantity", 0))
        if variant and resource and variant.resource_id != resource.pk:
            raise serializers.ValidationError({"variant_id": "Variant must belong to the selected resource."})
        if allocated > physical:
            raise serializers.ValidationError({"allocated_quantity": "Cannot exceed physical quantity."})
        location = attrs.get("storage_location", getattr(instance, "storage_location", ""))
        if resource and venue:
            existing = VenueStock.objects.filter(
                resource=resource, venue=venue, variant=variant, storage_location=location,
            )
            if instance:
                existing = existing.exclude(pk=instance.pk)
            if existing.exists():
                raise serializers.ValidationError("Stock already exists for this venue, resource, variant and storage location.")
        return attrs


class ResourceCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = ResourceCategory
        fields = ["id", "name"]


class VendorSerializer(serializers.ModelSerializer):
    class Meta:
        model = Vendor
        fields = ["id", "name", "phone", "gstin"]


class StockReceiptSerializer(serializers.ModelSerializer):
    cgst_rate = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)
    sgst_rate = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)
    igst_rate = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)

    class Meta:
        model = StockReceipt
        fields = [
            "id", "stock", "vendor", "quantity", "unit_cost", "gst_type", "gst_rate",
            "cgst_rate", "sgst_rate", "igst_rate", "invoice_number", "invoice_date",
            "invoice_file", "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def validate(self, attrs):
        if attrs.get("gst_type", StockReceipt.GSTType.NONE) == StockReceipt.GSTType.NONE and attrs.get("gst_rate", 0):
            raise serializers.ValidationError({"gst_rate": "GST rate must be zero for no GST."})
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        stock = VenueStock.objects.select_for_update().get(pk=validated_data["stock"].pk)
        validated_data["stock"] = stock
        receipt = StockReceipt.objects.create(**validated_data)
        stock.physical_quantity += receipt.quantity
        stock.save(update_fields=["physical_quantity", "updated_at"])
        return receipt


class ReceiveStockSerializer(serializers.Serializer):
    venue_id = serializers.PrimaryKeyRelatedField(source="venue", queryset=Venue.objects.all())
    storage_location = serializers.CharField(default="", required=False, allow_blank=True)
    quantity = serializers.IntegerField(min_value=1)
    vendor = serializers.PrimaryKeyRelatedField(queryset=Vendor.objects.all())
    unit_cost = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0)
    gst_type = serializers.ChoiceField(choices=StockReceipt.GSTType.choices, default="NONE")
    gst_rate = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=0, max_value=100, default=0)
    invoice_number = serializers.CharField(max_length=100)
    invoice_date = serializers.DateField()
    invoice_file = serializers.FileField()

    def validate(self, attrs):
        if attrs["gst_type"] == "NONE" and attrs["gst_rate"]:
            raise serializers.ValidationError({"gst_rate": "Must be zero for no GST."})
        from .models import validate_invoice_size
        from django.core.validators import FileExtensionValidator
        validate_invoice_size(attrs["invoice_file"])
        FileExtensionValidator(["pdf", "jpg", "jpeg", "png", "webp"])(attrs["invoice_file"])
        return attrs


def receive_stock(resource, variant, data):
    venue = data.pop("venue")
    location = data.pop("storage_location", "")
    stock, _ = VenueStock.objects.get_or_create(
        resource=resource, variant=variant, venue=venue, storage_location=location,
    )
    stock = VenueStock.objects.select_for_update().get(pk=stock.pk)
    StockReceipt.objects.create(stock=stock, **data)
    stock.physical_quantity += data["quantity"]
    stock.save(update_fields=["physical_quantity", "updated_at"])
