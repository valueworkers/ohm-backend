import django_filters

from .models import Patient

class PatientFilter(django_filters.FilterSet):
    # These aliases map Vaishnavi's filter names to the annotations added by
    # PatientViewSet.get_queryset in Ohm.
    onboading_date = django_filters.DateTimeFilter(field_name="onboading_date", lookup_expr="exact")
    onboarding_date = django_filters.DateTimeFilter(field_name="onboading_date", lookup_expr="exact")
    location_type = django_filters.CharFilter(field_name="location_type", lookup_expr="exact")
    booking_locality = django_filters.CharFilter(field_name="booking_locality", lookup_expr="exact")
    registered_after = django_filters.DateTimeFilter(field_name="registration_date", lookup_expr="gte")
    registered_before = django_filters.DateTimeFilter(field_name="registration_date", lookup_expr="lte")

    class Meta:
        model = Patient
        fields = [
            "gender", "blood_group", "registered_by", "is_probono",
            "is_registration_fees_paid", "is_deleted", "is_active",
            "registration_date",
        ]
