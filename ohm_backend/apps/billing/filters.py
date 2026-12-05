import django_filters

from .models import Patient

class PatientFilter(django_filters.FilterSet):
    # Keep the old query parameter spelling as an alias while using Ohm's
    # registration timestamp field.
    onboading_date = django_filters.DateFilter(field_name="registration_date", lookup_expr="date")
    onboarding_date = django_filters.DateFilter(field_name="registration_date", lookup_expr="date")
    registered_after = django_filters.DateFilter(field_name="registration_date", lookup_expr="gte")
    registered_before = django_filters.DateFilter(field_name="registration_date", lookup_expr="lte")

    class Meta:
        model = Patient
        fields = {
            "gender": ["exact", "icontains"],
            "blood_group": ["exact"],
            "registered_by": ["exact"],
            "is_probono": ["exact"],
            "is_registration_fees_paid": ["exact"],
            "is_deleted": ["exact"],
            "is_active": ["exact"],
            "registration_date": ["date", "gte", "lte"],
        }
