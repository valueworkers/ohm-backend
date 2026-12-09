from rest_framework import serializers

from .models import BugReport, Feature, Integration, Module


class FeatureSerializer(serializers.ModelSerializer):
    module_no = serializers.SlugRelatedField(
        source="module", slug_field="module_no", queryset=Module.objects.all()
    )
    module_name = serializers.CharField(source="module.name", read_only=True)

    class Meta:
        model = Feature
        fields = [
            "id", "module_no", "module_name", "feature_id", "name", "group", "notes",
            "regulations", "tech_integration", "priority", "complexity", "status",
            "sort_order", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
        # the model's UniqueConstraint (module, feature_id) is validated automatically
        # only when both fields are writable together, which they are here.


class ModuleSerializer(serializers.ModelSerializer):
    # annotated in ModuleViewSet.get_queryset()
    features_count = serializers.IntegerField(read_only=True)
    p0 = serializers.IntegerField(read_only=True)
    p1 = serializers.IntegerField(read_only=True)
    p2 = serializers.IntegerField(read_only=True)
    completed = serializers.IntegerField(read_only=True)
    in_progress = serializers.IntegerField(read_only=True)
    completion_pct = serializers.SerializerMethodField()
    phase_label = serializers.CharField(source="get_phase_display", read_only=True)

    class Meta:
        model = Module
        fields = [
            "id", "module_no", "name", "phase", "phase_label", "complexity", "tech_stack",
            "is_new", "features_count", "p0", "p1", "p2", "completed", "in_progress",
            "completion_pct", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_completion_pct(self, obj):
        total = getattr(obj, "features_count", 0) or 0
        return round(100 * (getattr(obj, "completed", 0) or 0) / total, 1) if total else 0.0


class ModuleDetailSerializer(ModuleSerializer):
    features = FeatureSerializer(many=True, read_only=True)

    class Meta(ModuleSerializer.Meta):
        fields = ModuleSerializer.Meta.fields + ["features"]


class IntegrationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Integration
        fields = [
            "id", "name", "integration_type", "purpose", "used_in", "protocol",
            "status", "sort_order", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class BugReportSerializer(serializers.ModelSerializer):
    module_no = serializers.SlugRelatedField(
        source="module", slug_field="module_no", queryset=Module.objects.all(), required=False, allow_null=True
    )
    feature = serializers.PrimaryKeyRelatedField(queryset=Feature.objects.all(), required=False, allow_null=True)
    feature_label = serializers.CharField(source="feature.__str__", read_only=True, default=None)
    reporter_name = serializers.SerializerMethodField()
    severity_label = serializers.CharField(source="get_severity_display", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)

    # only platform admins may change these (enforced in validate)
    TRIAGE_FIELDS = ("status", "assignee", "resolution_notes")

    class Meta:
        model = BugReport
        fields = [
            "id", "title", "description", "steps_to_reproduce", "expected_result", "actual_result",
            "module_no", "feature", "feature_label", "severity", "severity_label", "status", "status_label",
            "page_url", "reported_from_tenant", "reporter", "reporter_name", "assignee",
            "resolution_notes", "resolved_at", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "reporter", "reported_from_tenant", "resolved_at", "created_at", "updated_at"]

    def get_reporter_name(self, obj):
        u = obj.reporter
        return (u.get_full_name() or u.get_username()) if u else None

    def validate(self, attrs):
        user = self.context["request"].user
        is_admin = bool(user.is_superuser or user.is_staff)  # keep in sync with IsPlatformAdminOrReadOnly
        if not is_admin:
            blocked = [f for f in self.TRIAGE_FIELDS if f in attrs]
            if blocked:
                raise serializers.ValidationError({f: "Only a platform admin can change this." for f in blocked})
        feature, module = attrs.get("feature"), attrs.get("module")
        if feature and module and feature.module_id != module.id:
            raise serializers.ValidationError({"feature": "This feature does not belong to the selected module."})
        if feature and not module:
            attrs["module"] = feature.module
        return attrs
