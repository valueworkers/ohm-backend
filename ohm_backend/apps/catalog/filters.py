import django_filters
from django.db.models import Q
from .models import Resource, ResourceVariant, Service, Venue


class VenueFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    city = django_filters.CharFilter(field_name="location__city", lookup_expr="icontains")
    state = django_filters.CharFilter(field_name="location__state", lookup_expr="icontains")
    locality = django_filters.CharFilter(field_name="location__locality", lookup_expr="icontains")
    booking_type = django_filters.CharFilter(field_name="location__location_type", lookup_expr="iexact")
    location__location_type = django_filters.CharFilter(field_name="location__location_type", lookup_expr="iexact")
    min_capacity = django_filters.NumberFilter(field_name="capacity", lookup_expr="gte")
    max_capacity = django_filters.NumberFilter(field_name="capacity", lookup_expr="lte")
    is_active = django_filters.BooleanFilter()
    location__city__iexact = django_filters.CharFilter(field_name="location__city", lookup_expr="iexact")
    location__city__icontains = django_filters.CharFilter(field_name="location__city", lookup_expr="icontains")
    location__state__iexact = django_filters.CharFilter(field_name="location__state", lookup_expr="iexact")
    location__state__icontains = django_filters.CharFilter(field_name="location__state", lookup_expr="icontains")
    capacity__exact = django_filters.NumberFilter(field_name="capacity", lookup_expr="exact")
    capacity__gte = django_filters.NumberFilter(field_name="capacity", lookup_expr="gte")
    capacity__lte = django_filters.NumberFilter(field_name="capacity", lookup_expr="lte")
    manager = django_filters.NumberFilter(field_name="manager__id")
    staff = django_filters.NumberFilter(field_name="staff__id")
    location = django_filters.NumberFilter(field_name="location__id")
    rooms__gte = django_filters.NumberFilter(field_name="rooms", lookup_expr="gte")
    rooms__lte = django_filters.NumberFilter(field_name="rooms", lookup_expr="lte")
    rooms__exact = django_filters.NumberFilter(field_name="rooms", lookup_expr="exact")
    floors__gte = django_filters.NumberFilter(field_name="floors", lookup_expr="gte")
    floors__lte = django_filters.NumberFilter(field_name="floors", lookup_expr="lte")
    min_rooms = django_filters.NumberFilter(field_name="rooms", lookup_expr="gte")
    max_rooms = django_filters.NumberFilter(field_name="rooms", lookup_expr="lte")
    min_floors = django_filters.NumberFilter(field_name="floors", lookup_expr="gte")
    max_floors = django_filters.NumberFilter(field_name="floors", lookup_expr="lte")
    has_photos = django_filters.BooleanFilter(method="filter_has_photos")
    has_logo = django_filters.BooleanFilter(method="filter_has_logo")
    occupancy_types = django_filters.CharFilter(method="filter_occupancy_types")
    occupancy_type = django_filters.CharFilter(method="filter_occupancy_types")

    class Meta:
        model = Venue
        fields = [
            "name",
            "city",
            "state",
            "locality",
            "booking_type",
            "location__location_type",
            "is_active",
            "min_capacity",
            "max_capacity",
            "manager",
            "staff",
            "location",
            "rooms__gte",
            "rooms__lte",
            "rooms__exact",
            "floors__gte",
            "floors__lte",
            "min_rooms",
            "max_rooms",
            "min_floors",
            "max_floors",
            "has_photos",
            "has_logo",
            "location__city__iexact",
            "location__city__icontains",
            "location__state__iexact",
            "location__state__icontains",
            "capacity__exact",
            "capacity__gte",
            "capacity__lte",
            "occupancy_types",
            "occupancy_type",
        ]

    def filter_has_photos(self, queryset, name, value):
        return queryset.filter(photos__isnull=not value).distinct()

    def filter_has_logo(self, queryset, name, value):
        return queryset.exclude(logo="").exclude(logo=None) if value else queryset.filter(logo__in=["", None])

    def filter_occupancy_types(self, queryset, name, value):
        values = [v.strip().upper() for v in value.split(",") if v.strip()]
        if not values:
            return queryset
        query = Q()
        for occ in values:
            query |= Q(occupancy_types__icontains=f'"{occ}"')
        return queryset.filter(query)


class ServiceFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    city = django_filters.CharFilter(lookup_expr="icontains")
    city__iexact = django_filters.CharFilter(field_name="city", lookup_expr="iexact")
    city__icontains = django_filters.CharFilter(field_name="city", lookup_expr="icontains")
    service_type = django_filters.CharFilter(lookup_expr="exact")
    booking_type = django_filters.CharFilter(field_name="service_type", lookup_expr="iexact")
    locality = django_filters.CharFilter(method="filter_locality")
    location = django_filters.NumberFilter(method="filter_location")
    venue__location__locality = django_filters.CharFilter(method="filter_locality")
    venue = django_filters.ModelChoiceFilter(queryset=Venue.objects.filter(is_deleted=False))
    is_active = django_filters.BooleanFilter()
    manager = django_filters.NumberFilter(field_name="manager__id")
    staff = django_filters.NumberFilter(field_name="staff__id")
    owner = django_filters.NumberFilter(field_name="owner__id")
    venue__location = django_filters.NumberFilter(field_name="venue__location__id")
    min_price = django_filters.NumberFilter(field_name="quick_info__starting_price", lookup_expr="gte")
    max_price = django_filters.NumberFilter(field_name="quick_info__starting_price", lookup_expr="lte")
    tags = django_filters.CharFilter(method="filter_tags")
    has_photos = django_filters.BooleanFilter(method="filter_has_photos")
    has_logo = django_filters.BooleanFilter(method="filter_has_logo")
    occupancy_types = django_filters.CharFilter(method="filter_occupancy_types")
    occupancy_type = django_filters.CharFilter(method="filter_occupancy_types")

    class Meta:
        model = Service
        fields = ["name", "city", "service_type", "booking_type", "locality", "location", "venue__location__locality", "venue", "is_active", "manager", "staff", "owner", "venue__location", "min_price", "max_price", "tags", "has_photos", "has_logo", "city__iexact", "city__icontains"]

    def filter_locality(self, queryset, name, value):
        return queryset.filter(venue__location__locality__icontains=value).distinct()

    def filter_location(self, queryset, name, value):
        return queryset.filter(venue__location_id=value).distinct()

    def filter_tags(self, queryset, name, value):
        return queryset.filter(tags__contains=[value])

    def filter_has_photos(self, queryset, name, value):
        return queryset.filter(photos__isnull=not value).distinct()

    def filter_has_logo(self, queryset, name, value):
        return queryset.exclude(logo="").exclude(logo=None) if value else queryset.filter(logo__in=["", None])

    def filter_occupancy_types(self, queryset, name, value):
        values = [v.strip().upper() for v in value.split(",") if v.strip()]
        if not values:
            return queryset
        query = Q()
        for occ in values:
            query |= Q(occupancy_types__icontains=f'"{occ}"')
        return queryset.filter(query)


class ResourceFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    brand = django_filters.CharFilter(lookup_expr="icontains")
    brand__iexact = django_filters.CharFilter(field_name="brand", lookup_expr="iexact")
    category = django_filters.CharFilter(lookup_expr="icontains")
    category__iexact = django_filters.CharFilter(field_name="category", lookup_expr="iexact")
    venue = django_filters.ModelChoiceFilter(queryset=Venue.objects.filter(is_deleted=False))
    service = django_filters.ModelChoiceFilter(queryset=Service.objects.filter(is_deleted=False))
    min_available = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="gte")
    is_active = django_filters.BooleanFilter()
    min_quantity = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="gte")
    max_quantity = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="lte")
    min_rent_price = django_filters.NumberFilter(field_name="rent_price_per_unit_per_day", lookup_expr="gte")
    max_rent_price = django_filters.NumberFilter(field_name="rent_price_per_unit_per_day", lookup_expr="lte")
    min_price = django_filters.NumberFilter(method="filter_min_price")
    max_price = django_filters.NumberFilter(method="filter_max_price")
    has_variants = django_filters.BooleanFilter(method="filter_has_variants")
    tags = django_filters.CharFilter(method="filter_tags")
    has_photos = django_filters.BooleanFilter(method="filter_has_photos")

    class Meta:
        model = Resource
        fields = [
            "name",
            "brand",
            "brand__iexact",
            "category",
            "category__iexact",
            "venue",
            "service",
            "min_available",
            "is_active",
            "min_quantity",
            "max_quantity",
            "min_rent_price",
            "max_rent_price",
            "min_price",
            "max_price",
            "has_variants",
            "tags",
            "has_photos",
        ]

    def filter_min_price(self, queryset, name, value):
        return queryset.filter(variants__price__gte=value).distinct()

    def filter_max_price(self, queryset, name, value):
        return queryset.filter(variants__price__lte=value).distinct()

    def filter_has_variants(self, queryset, name, value):
        variant_resource_ids = ResourceVariant.objects.exclude(option_values={}).values("resource_id")
        if value:
            return queryset.filter(id__in=variant_resource_ids)
        return queryset.exclude(id__in=variant_resource_ids)

    def filter_tags(self, queryset, name, value):
        return queryset.filter(tags__contains=[value])

    def filter_has_photos(self, queryset, name, value):
        return queryset.filter(photos__isnull=not value).distinct()


class ResourceVariantFilter(django_filters.FilterSet):
    resource = django_filters.ModelChoiceFilter(queryset=Resource.objects.filter(is_deleted=False))
    is_active = django_filters.BooleanFilter()
    min_price = django_filters.NumberFilter(field_name="price", lookup_expr="gte")
    max_price = django_filters.NumberFilter(field_name="price", lookup_expr="lte")
    min_available = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="gte")
    min_quantity = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="gte")
    max_quantity = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="lte")
    in_stock = django_filters.BooleanFilter(method="filter_in_stock")

    class Meta:
        model = ResourceVariant
        fields = [
            "resource",
            "is_active",
            "min_price",
            "max_price",
            "min_available",
            "min_quantity",
            "max_quantity",
            "in_stock",
        ]

    def filter_in_stock(self, queryset, name, value):
        return queryset.filter(available_quantity__gt=0) if value else queryset.filter(available_quantity=0)
