import django_filters as df

from .models import BugReport, Feature, Integration, Module


class ModuleFilter(df.FilterSet):
    class Meta:
        model = Module
        fields = ["phase", "complexity", "is_new"]


class FeatureFilter(df.FilterSet):
    module_no = df.NumberFilter(field_name="module__module_no")
    phase = df.NumberFilter(field_name="module__phase")
    group = df.CharFilter(lookup_expr="icontains")
    has_feature_id = df.BooleanFilter(field_name="feature_id", lookup_expr="isnull", exclude=True)

    class Meta:
        model = Feature
        fields = ["module_no", "phase", "priority", "complexity", "status", "group"]


class IntegrationFilter(df.FilterSet):
    integration_type = df.CharFilter(lookup_expr="iexact")
    used_in = df.CharFilter(lookup_expr="icontains")

    class Meta:
        model = Integration
        fields = ["integration_type", "used_in", "status", "protocol"]


class BugReportFilter(df.FilterSet):
    module_no = df.NumberFilter(field_name="module__module_no")
    created_after = df.DateFilter(field_name="created_at", lookup_expr="date__gte")
    created_before = df.DateFilter(field_name="created_at", lookup_expr="date__lte")

    class Meta:
        model = BugReport
        fields = ["status", "severity", "module_no", "feature", "assignee", "reporter", "reported_from_tenant"]
