import django_filters

from .models import Invoice, InvoiceItem, Patient, Payment, PrimaryOrder, SecondaryOrder
from .utils import (
    INVOICE_LOCATION_PATHS,
    PAYMENT_LOCATION_PATHS,
    PRIMARY_ORDER_LOCATION_PATHS,
    apply_location_filters,
)


class _LocationFilterMixin:
    """Shared FilterSet methods delegating to apply_location_filters."""

    location_paths: dict = {}

    def filter_booking_type(self, queryset, name, value):
        return apply_location_filters(queryset, self.location_paths, booking_type=value)

    def filter_locality(self, queryset, name, value):
        return apply_location_filters(queryset, self.location_paths, locality=value)

    def filter_location(self, queryset, name, value):
        return apply_location_filters(queryset, self.location_paths, location=value)


class PatientFilter(django_filters.FilterSet):
    # These aliases map Vaishnavi's filter names to the annotations added by
    # PatientViewSet.get_queryset in Ohm.
    onboading_date = django_filters.DateTimeFilter(field_name="onboading_date", lookup_expr="exact")
    onboarding_date = django_filters.DateTimeFilter(field_name="onboading_date", lookup_expr="exact")
    location_type = django_filters.CharFilter(field_name="location_type", lookup_expr="exact")
    booking_locality = django_filters.CharFilter(field_name="booking_locality", lookup_expr="exact")
    locality = django_filters.CharFilter(field_name="booking_locality", lookup_expr="icontains")
    registered_after = django_filters.DateTimeFilter(field_name="registration_date", lookup_expr="gte")
    registered_before = django_filters.DateTimeFilter(field_name="registration_date", lookup_expr="lte")

    class Meta:
        model = Patient
        fields = [
            "gender", "blood_group", "registered_by", "is_probono",
            "is_registration_fees_paid", "is_deleted", "is_active",
            "registration_date",
        ]


class PrimaryOrderFilter(_LocationFilterMixin, django_filters.FilterSet):
    """Filter primary bookings including booking_type, locality, and location."""

    location_paths = PRIMARY_ORDER_LOCATION_PATHS

    locality = django_filters.CharFilter(method="filter_locality")
    location = django_filters.NumberFilter(method="filter_location")
    venue = django_filters.NumberFilter(method="filter_venue")
    service = django_filters.NumberFilter(method="filter_service")

    class Meta:
        model = PrimaryOrder
        fields = ("patient", "booking_type", "booking_entity", "status")

    def filter_venue(self, queryset, name, value):
        return queryset.filter(secondary_orders__venue_id=value).distinct()

    def filter_service(self, queryset, name, value):
        return queryset.filter(secondary_orders__service_id=value).distinct()


class SecondaryOrderFilter(django_filters.FilterSet):
    """Filter secondary booking periods including booking_type, locality, and location."""

    locality = django_filters.CharFilter(field_name="venue__location__locality", lookup_expr="icontains")
    location = django_filters.NumberFilter(field_name="venue__location_id")

    class Meta:
        model = SecondaryOrder
        fields = {
            "primary_order": ["exact"],
            "primary_order__patient": ["exact"],
            "booking_type": ["exact"],
            "venue": ["exact"],
            "venue__location": ["exact"],
            "venue__location__locality": ["exact", "icontains"],
            "status": ["exact", "in"],
            "start_datetime": ["exact", "gte", "lte"],
            "end_datetime": ["exact", "gte", "lte"],
            "is_registration_fee": ["exact"],
        }


class InvoiceFilter(_LocationFilterMixin, django_filters.FilterSet):
    """Filter invoices including booking_type, locality, and location across order/venue links."""

    location_paths = INVOICE_LOCATION_PATHS

    booking_type = django_filters.CharFilter(method="filter_booking_type")
    locality = django_filters.CharFilter(method="filter_locality")
    location = django_filters.NumberFilter(method="filter_location")

    class Meta:
        model = Invoice
        fields = {
            "patient__first_name": ["exact", "icontains"],
            "patient__last_name": ["exact", "icontains"],
            "patient": ["exact"],
            "period_start": ["gte"],
            "period_end": ["lte"],
            "secondary_order__primary_order__booking_type": ["exact"],
            "secondary_order__booking_type": ["exact"],
            "ternary_order__booking_type": ["exact"],
            "venue": ["exact"],
            "service": ["exact"],
            "status": ["exact"],
        }


class ResourceInvoiceFilter(django_filters.FilterSet):
    """Filter dedicated monthly/aggregate resource invoices."""

    patient = django_filters.NumberFilter(field_name="patient_id")
    status = django_filters.CharFilter(field_name="status", lookup_expr="exact")
    invoice_number = django_filters.CharFilter(field_name="invoice_number", lookup_expr="icontains")
    year = django_filters.NumberFilter(field_name="period_end__year")
    month = django_filters.NumberFilter(field_name="period_end__month")
    issue_date__gte = django_filters.DateFilter(field_name="issue_date", lookup_expr="gte")
    issue_date__lte = django_filters.DateFilter(field_name="issue_date", lookup_expr="lte")

    class Meta:
        model = Invoice
        fields = [
            "patient",
            "status",
            "invoice_number",
            "year",
            "month",
            "issue_date__gte",
            "issue_date__lte",
        ]


class PatientResourceMappingFilter(django_filters.FilterSet):
    """Filter resource-to-patient InvoiceItem mappings by patient, resource, date, UOM, and invoice."""

    patient = django_filters.NumberFilter(field_name="invoice__patient_id")
    invoice = django_filters.NumberFilter(field_name="invoice_id")
    invoice_status = django_filters.CharFilter(field_name="invoice__status", lookup_expr="exact")
    resource = django_filters.NumberFilter(field_name="resource_id")
    resource_variant = django_filters.NumberFilter(field_name="resource_variant_id")
    date = django_filters.DateFilter(field_name="date", lookup_expr="exact")
    date__gte = django_filters.DateFilter(field_name="date", lookup_expr="gte")
    date__lte = django_filters.DateFilter(field_name="date", lookup_expr="lte")
    year = django_filters.NumberFilter(field_name="date__year")
    month = django_filters.NumberFilter(field_name="date__month")
    uom = django_filters.CharFilter(field_name="uom", lookup_expr="exact")

    class Meta:
        model = InvoiceItem
        fields = [
            "patient",
            "invoice",
            "invoice_status",
            "resource",
            "resource_variant",
            "date",
            "date__gte",
            "date__lte",
            "year",
            "month",
            "uom",
        ]


class PaymentFilter(_LocationFilterMixin, django_filters.FilterSet):
    """Filter payments including booking_type, locality, and location via linked invoice."""

    location_paths = PAYMENT_LOCATION_PATHS

    booking_type = django_filters.CharFilter(method="filter_booking_type")
    locality = django_filters.CharFilter(method="filter_locality")
    location = django_filters.NumberFilter(method="filter_location")

    class Meta:
        model = Payment
        fields = {
            "invoice_id": ["exact"],
            "is_verified": ["exact"],
            "method": ["exact"],
            "paid_date": ["month", "year"],
            "patient": ["exact"],
            "mapping_status": ["exact"],
            "invoice__invoice_number": ["exact", "icontains"],
            "invoice__status": ["exact"],
            "invoice__total_amount": ["exact", "gte", "lte"],
            "invoice__remaining_amount": ["exact", "gte", "lte"],
        }
