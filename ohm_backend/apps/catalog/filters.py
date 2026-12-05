import django_filters
from .models import Resource, Service, Venue


class VenueFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    city = django_filters.CharFilter(field_name="location__city", lookup_expr="icontains")
    state = django_filters.CharFilter(field_name="location__state", lookup_expr="icontains")
    locality = django_filters.CharFilter(field_name="location__locality", lookup_expr="icontains")
    min_capacity = django_filters.NumberFilter(field_name="capacity", lookup_expr="gte")
    max_capacity = django_filters.NumberFilter(field_name="capacity", lookup_expr="lte")
    min_price = django_filters.NumberFilter(field_name="price_per_event", lookup_expr="gte")
    max_price = django_filters.NumberFilter(field_name="price_per_event", lookup_expr="lte")
    is_active = django_filters.BooleanFilter()
    external_decorators_allow = django_filters.BooleanFilter()
    external_caterers_allow = django_filters.BooleanFilter()
    location__city__iexact = django_filters.CharFilter(field_name="location__city", lookup_expr="iexact")
    location__city__icontains = django_filters.CharFilter(field_name="location__city", lookup_expr="icontains")
    location__state__iexact = django_filters.CharFilter(field_name="location__state", lookup_expr="iexact")
    location__state__icontains = django_filters.CharFilter(field_name="location__state", lookup_expr="icontains")
    capacity__exact = django_filters.NumberFilter(field_name="capacity", lookup_expr="exact")
    capacity__gte = django_filters.NumberFilter(field_name="capacity", lookup_expr="gte")
    capacity__lte = django_filters.NumberFilter(field_name="capacity", lookup_expr="lte")
    price_per_event__gte = django_filters.NumberFilter(field_name="price_per_event", lookup_expr="gte")
    price_per_event__lte = django_filters.NumberFilter(field_name="price_per_event", lookup_expr="lte")
    external_decorators_allow__iexact = django_filters.BooleanFilter(field_name="external_decorators_allow", lookup_expr="exact")
    external_caterers_allow__iexact = django_filters.BooleanFilter(field_name="external_caterers_allow", lookup_expr="exact")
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

    class Meta:
        model = Venue
        fields = [
            "name",
            "city",
            "state",
            "locality",
            "is_active",
            "min_capacity",
            "max_capacity",
            "min_price",
            "max_price",
            "external_decorators_allow",
            "external_caterers_allow",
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
            "price_per_event__gte",
            "price_per_event__lte",
            "external_decorators_allow__iexact",
            "external_caterers_allow__iexact",
        ]

    def filter_has_photos(self, queryset, name, value):
        return queryset.filter(photos__isnull=not value).distinct()

    def filter_has_logo(self, queryset, name, value):
        return queryset.exclude(logo="").exclude(logo=None) if value else queryset.filter(logo__in=["", None])


class ServiceFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    city = django_filters.CharFilter(lookup_expr="icontains")
    city__iexact = django_filters.CharFilter(field_name="city", lookup_expr="iexact")
    city__icontains = django_filters.CharFilter(field_name="city", lookup_expr="icontains")
    service_type = django_filters.CharFilter(lookup_expr="exact")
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

    class Meta:
        model = Service
        fields = ["name", "city", "service_type", "venue", "is_active", "manager", "staff", "owner", "venue__location", "min_price", "max_price", "tags", "has_photos", "has_logo", "city__iexact", "city__icontains"]

    def filter_tags(self, queryset, name, value):
        return queryset.filter(tags__contains=[value])

    def filter_has_photos(self, queryset, name, value):
        return queryset.filter(photos__isnull=not value).distinct()

    def filter_has_logo(self, queryset, name, value):
        return queryset.exclude(logo="").exclude(logo=None) if value else queryset.filter(logo__in=["", None])


class ResourceFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    venue = django_filters.ModelChoiceFilter(queryset=Venue.objects.filter(is_deleted=False))
    service = django_filters.ModelChoiceFilter(queryset=Service.objects.filter(is_deleted=False))
    min_available = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="gte")
    is_active = django_filters.BooleanFilter()
    manager = django_filters.NumberFilter(field_name="manager__id")
    staff = django_filters.NumberFilter(field_name="staff__id")
    owner = django_filters.NumberFilter(field_name="owner__id")
    min_quantity = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="gte")
    max_quantity = django_filters.NumberFilter(field_name="available_quantity", lookup_expr="lte")
    min_price = django_filters.NumberFilter(field_name="sell_price_per_unit", lookup_expr="gte")
    max_price = django_filters.NumberFilter(field_name="sell_price_per_unit", lookup_expr="lte")
    tags = django_filters.CharFilter(method="filter_tags")
    has_photos = django_filters.BooleanFilter(method="filter_has_photos")

    class Meta:
        model = Resource
        fields = ["name", "venue", "service", "min_available", "is_active", "manager", "staff", "owner", "min_quantity", "max_quantity", "min_price", "max_price", "tags", "has_photos"]

    def filter_tags(self, queryset, name, value):
        return queryset.filter(tags__contains=[value])

    def filter_has_photos(self, queryset, name, value):
        return queryset.filter(photos__isnull=not value).distinct()
