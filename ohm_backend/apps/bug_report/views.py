from django.db.models import Count, Q
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters, permissions, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from .filters import BugReportFilter, FeatureFilter, IntegrationFilter, ModuleFilter
from .models import BugReport, Feature, Integration, Module
from .serializers import (
    BugReportSerializer, FeatureSerializer, IntegrationSerializer, ModuleDetailSerializer, ModuleSerializer,
)


class IsPlatformAdminOrReadOnly(permissions.BasePermission):
    """Any logged-in user may read; only an ohm platform admin may write.

    Swap the `can_write` line for your existing platform-admin permission
    (the one already used on the TenantProvisioning endpoints).
    """

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        return bool(request.user.is_superuser or request.user.is_staff)  # <- replace


def _counts():
    return dict(
        features_count=Count("features"),
        p0=Count("features", filter=Q(features__priority="P0")),
        p1=Count("features", filter=Q(features__priority="P1")),
        p2=Count("features", filter=Q(features__priority="P2")),
        completed=Count("features", filter=Q(features__status="Completed")),
        in_progress=Count("features", filter=Q(features__status="In Progress")),
    )


class ModuleViewSet(viewsets.ModelViewSet):
    permission_classes = [IsPlatformAdminOrReadOnly]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = ModuleFilter
    search_fields = ["name", "tech_stack"]
    ordering_fields = ["module_no", "name", "phase", "features_count", "completed"]
    ordering = ["module_no"]

    def get_queryset(self):
        return Module.objects.annotate(**_counts())

    def get_serializer_class(self):
        return ModuleDetailSerializer if self.action == "retrieve" else ModuleSerializer

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Roll-up equivalent to the TOTAL row of the Module Overview sheet."""
        agg = Feature.objects.aggregate(
            features=Count("id"),
            p0=Count("id", filter=Q(priority="P0")),
            p1=Count("id", filter=Q(priority="P1")),
            p2=Count("id", filter=Q(priority="P2")),
            completed=Count("id", filter=Q(status="Completed")),
            in_progress=Count("id", filter=Q(status="In Progress")),
            planned=Count("id", filter=Q(status="Planned")),
        )
        agg["modules"] = Module.objects.count()
        agg["completion_pct"] = round(100 * agg["completed"] / agg["features"], 1) if agg["features"] else 0.0
        agg["by_phase"] = list(
            Module.objects.values("phase").annotate(modules=Count("id", distinct=True), features=Count("features"))
            .order_by("phase")
        )
        return Response(agg)


class FeatureViewSet(viewsets.ModelViewSet):
    queryset = Feature.objects.select_related("module")
    serializer_class = FeatureSerializer
    permission_classes = [IsPlatformAdminOrReadOnly]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = FeatureFilter
    search_fields = ["feature_id", "name", "notes", "tech_integration", "regulations"]
    ordering_fields = ["sort_order", "feature_id", "name", "priority", "status", "module__module_no"]
    ordering = ["sort_order"]


class IntegrationViewSet(viewsets.ModelViewSet):
    queryset = Integration.objects.all()
    serializer_class = IntegrationSerializer
    permission_classes = [IsPlatformAdminOrReadOnly]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = IntegrationFilter
    search_fields = ["name", "purpose", "used_in", "protocol"]
    ordering_fields = ["sort_order", "name", "integration_type", "status"]
    ordering = ["sort_order"]


def _is_platform_admin(user):
    return bool(user.is_superuser or user.is_staff)  # <- same stand-in as IsPlatformAdminOrReadOnly


class BugReportViewSet(viewsets.ModelViewSet):
    """Anyone logged in can file a bug and see their own; platform admins see and triage all.

    Reporters cannot delete; only admins can.
    """

    serializer_class = BugReportSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = BugReportFilter
    search_fields = ["title", "description", "steps_to_reproduce"]
    ordering_fields = ["created_at", "updated_at", "severity", "status"]
    ordering = ["-created_at"]

    def get_queryset(self):
        qs = BugReport.objects.select_related("module", "feature", "reporter", "assignee")
        user = self.request.user
        return qs if _is_platform_admin(user) else qs.filter(reporter=user)

    def get_permissions(self):
        if self.action == "destroy":
            return [permissions.IsAuthenticated(), IsPlatformAdminOrReadOnly()]
        return super().get_permissions()

    def perform_create(self, serializer):
        tenant = getattr(self.request, "tenant", None)
        serializer.save(
            reporter=self.request.user,
            reported_from_tenant=getattr(tenant, "schema_name", "") or "",
        )

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Open-bug counts by status and severity (scoped to what the caller can see)."""
        qs = self.filter_queryset(self.get_queryset())
        return Response({
            "total": qs.count(),
            "by_status": list(qs.values("status").annotate(count=Count("id")).order_by("status")),
            "by_severity": list(qs.values("severity").annotate(count=Count("id")).order_by("severity")),
        })
