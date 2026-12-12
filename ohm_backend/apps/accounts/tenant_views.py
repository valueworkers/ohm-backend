from django.db import connection, transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
import hashlib
import secrets
from datetime import timedelta

from django.utils import timezone
from django.db.models.functions import Coalesce
from rest_framework.decorators import action
from rest_framework import mixins, status, viewsets
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from config.pagination import StandardResultsSetPagination

from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters
from django.contrib.auth.models import Group, Permission
import django_filters
from apps.accounts.constants import (
    BUILTIN_PROTECTED_GROUPS,
    EMPLOYEE_ROLE_NAMES,
    ROLE_CUSTOMER,
    ROLE_OPS_ADMIN,
    ROLE_STAFF,
    ROLE_TENANT_ADMIN,
    build_group_name_q,
    find_group_ci,
    normalize_role_name,
)
from apps.accounts.models import (
    EmployeeProfile, ShiftSchedule, StaffForHire,
    User, UserDocument, UserDocumentFile, UserSession,
)
from apps.accounts.permissions import DenyCustomerAccess, DynamicModelPermissions, IsTenantSchema, is_customer_only
from apps.accounts.serializers import (
    CustomerRegisterSerializer,
    BulkEmployeeUploadSerializer,
    OTPPasswordResetSerializer,
    OTPRequestSerializer,
    UnifiedLoginSerializer,
    OwnerCreateSerializer,
    OwnerSerializer,
    UserSerializer,
    OpsManagerSerializer,
    GroupSerializer,
    PermissionSerializer,
    CustomerListSerializer,
    EmployeeTerminationSerializer,
    MedicareEmployeeSerializer,
    MedicareUserSerializer,
    ShiftScheduleSerializer,
    StaffForHireSerializer,
    UserDocumentSerializer,
)
from apps.accounts.throttles import AuthIdentityThrottle, OTPIdentityThrottle

from .helpers import consume_otp, find_user, has_password, issue_otp

# ------------------------ Shared response helpers ------------------------

"""Tenant workspace registration and administration views."""

class TenantRegistrationCreateView(APIView):
    """Let a provider's customers create login accounts in that provider's schema."""

    authentication_classes = []
    permission_classes = [AllowAny, IsTenantSchema]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "tenant_registration_create"

    def post(self, request):
        serializer = CustomerRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            user = User.objects.create_user(**data)
            customer_group = find_group_ci(ROLE_CUSTOMER)
            if customer_group:
                user.groups.add(customer_group)
        return Response({"email": user.email}, status=status.HTTP_201_CREATED)

class UserViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Let a provider's Tenant Admin manage accounts stored in that provider's schema."""

    serializer_class = UserSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        queryset = User.objects.all().order_by("id").prefetch_related(
            "groups", "user_permissions"
        )
        if is_customer_only(self.request.user):
            return queryset.filter(pk=self.request.user.pk)

        group = self.request.query_params.get("group") or self.request.query_params.get("role")
        if group:
            if str(group).isdigit():
                queryset = queryset.filter(groups__id=group)
            else:
                queryset = queryset.filter(groups__name__iexact=group)

        search = self.request.query_params.get("q")
        if search:
            queryset = queryset.filter(
                Q(email__icontains=search) | Q(first_name__icontains=search)
                | Q(middle_name__icontains=search) | Q(last_name__icontains=search)
            )

        return queryset.distinct()

    def perform_update(self, serializer):
        if is_customer_only(self.request.user):
            forbidden = {"groups", "user_permissions", "role", "is_active", "email"} & set(self.request.data.keys())
            if forbidden:
                raise PermissionDenied("Customers cannot modify role, permission, email, or account status fields.")
        serializer.save()


class OpsManagerViewSet(viewsets.ModelViewSet):
    """CRUD for accounts assigned to the Ops Admin group."""
    serializer_class = OpsManagerSerializer
    permission_classes = [DynamicModelPermissions, IsTenantSchema, DenyCustomerAccess]
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

    def get_queryset(self):
        return User.objects.filter(
            groups__name__iexact=ROLE_OPS_ADMIN, is_deleted=False
        ).distinct().order_by("id").prefetch_related("groups")

    def perform_destroy(self, instance):
        instance.soft_delete()

class GroupViewSet(viewsets.ModelViewSet):
    """CRUD for Django permission groups (used as roles)."""

    serializer_class = GroupSerializer
    queryset = Group.objects.prefetch_related("permissions__content_type", "user_set").order_by("name")
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["name"]
    ordering_fields = ["name", "id"]
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]

    def destroy(self, request, *args, **kwargs):
        group = self.get_object()
        if normalize_role_name(group.name) in BUILTIN_PROTECTED_GROUPS:
            raise ValidationError({"name": "Built-in permission groups cannot be deleted."})
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["get", "post", "delete"], url_path="users")
    def users(self, request, pk=None):
        """List, add, or remove users in this permission group / role."""
        group = self.get_object()
        if request.method == "GET":
            users = group.user_set.all().order_by("id")
            return Response([
                {
                    "id": u.id,
                    "email": u.email,
                    "first_name": u.first_name,
                    "last_name": u.last_name,
                    "is_active": u.is_active,
                }
                for u in users
            ])

        user_id = request.data.get("user_id")
        user_ids = request.data.get("user_ids")
        if not user_id and not user_ids and request.method == "DELETE":
            user_id = request.query_params.get("user_id")

        target_ids = list(user_ids) if user_ids else ([user_id] if user_id else [])
        if not target_ids:
            raise ValidationError({"user_id": "Provide user_id or user_ids."})

        target_users = list(User.objects.filter(pk__in=target_ids))
        if not target_users:
            raise ValidationError({"user_id": "No matching active users found."})

        if request.method == "POST":
            for u in target_users:
                u.groups.add(group)
            return Response({
                "message": f"Added {len(target_users)} user(s) to group '{group.name}'.",
                "group_id": group.id,
                "users": [u.id for u in target_users],
            }, status=status.HTTP_200_OK)

        if request.method == "DELETE":
            if normalize_role_name(group.name) == ROLE_TENANT_ADMIN:
                for u in target_users:
                    if u.is_active:
                        other_admins = User.objects.filter(
                            is_active=True, groups__name__iexact=ROLE_TENANT_ADMIN
                        ).exclude(pk=u.pk).exists()
                        if not other_admins:
                            raise ValidationError({"detail": "Cannot remove the last active Tenant Admin from the group."})
            for u in target_users:
                u.groups.remove(group)
            return Response(status=status.HTTP_204_NO_CONTENT)


class PermissionViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only view for available Django permissions."""

    serializer_class = PermissionSerializer
    queryset = Permission.objects.select_related("content_type").order_by("content_type__app_label", "codename")
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ["content_type__app_label", "content_type__model"]
    search_fields = ["name", "codename", "content_type__app_label", "content_type__model"]
    ordering_fields = ["codename", "name", "id"]
    http_method_names = ["get", "head", "options"]

    @action(detail=False, methods=["get"], url_path="grouped")
    def grouped(self, request):
        """Return permissions grouped by app_label and model, mirroring Django Admin structure."""
        permissions = self.filter_queryset(self.get_queryset())
        grouped_data = {}
        for perm in permissions:
            app_label = perm.content_type.app_label
            model_name = perm.content_type.model
            if app_label not in grouped_data:
                grouped_data[app_label] = {}
            if model_name not in grouped_data[app_label]:
                grouped_data[app_label][model_name] = []
            grouped_data[app_label][model_name].append({
                "id": perm.id,
                "name": perm.name,
                "codename": perm.codename,
            })
        return Response(grouped_data)


class ShiftScheduleViewSet(viewsets.ModelViewSet):
    queryset = ShiftSchedule.objects.all()
    serializer_class = ShiftScheduleSerializer
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

class EmployeeFilter(django_filters.FilterSet):
    user_type = django_filters.CharFilter(method="filter_user_type")
    user_type__in = django_filters.CharFilter(method="filter_user_type_in")

    class Meta:
        model = User
        fields = {
            "is_active": ["exact"],
            "is_deleted": ["exact"],
            "city": ["exact", "icontains"],
            "date_joined": ["gte", "lte"],
            "employee_profile__category": ["exact", "in"],
            "employee_profile__termination_type": ["exact", "in", "isnull"],
        }

    def filter_user_type(self, queryset, name, value):
        canonical = normalize_role_name(value)
        return queryset.filter(groups__name__iexact=canonical).distinct()

    def filter_user_type_in(self, queryset, name, value):
        values = [item.strip() for item in value.split(",") if item.strip()]
        if not values:
            return queryset
        return queryset.filter(build_group_name_q(*values)).distinct()


class EmployeeViewSet(viewsets.ModelViewSet):
    permission_classes = [DynamicModelPermissions, DenyCustomerAccess]
    serializer_class = MedicareEmployeeSerializer
    filterset_class = EmployeeFilter
    search_fields = ["first_name", "middle_name", "last_name", "email", "mobile_number", "employee_profile__employee_id"]
    ordering_fields = ["id", "first_name", "last_name", "date_joined"]
    ordering = ["id"]

    def get_queryset(self):
        queryset = User.objects.employees().select_related("employee_profile", "employee_profile__shift")
        if self.action == "list":
            term = self.request.query_params.get("q")
            if term:
                queryset = queryset.filter(Q(email__icontains=term) | Q(first_name__icontains=term) | Q(last_name__icontains=term) | Q(employee_profile__employee_id__icontains=term))
            active = self.request.query_params.get("is_active")
            if active is not None:
                queryset = queryset.filter(is_active=active.lower() == "true")
            category = self.request.query_params.get("category")
            if category:
                queryset = queryset.filter(employee_profile__category=category)
            termination = self.request.query_params.get("termination_type")
            if termination:
                queryset = queryset.filter(employee_profile__termination_type=termination)
        return queryset.order_by(*self.ordering)

    def destroy(self, request, *args, **kwargs):
        employee = self.get_object()
        profile = get_object_or_404(EmployeeProfile, user=employee)
        serializer = EmployeeTerminationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            profile.terminate(data["termination_type"], data.get("reason"), data.get("last_working_day"))
        except Exception as exc:
            if hasattr(exc, "message_dict"):
                raise ValidationError(exc.message_dict)
            raise
        return Response({"message": "Employee terminated."})

    @action(detail=True, methods=["post"], url_path="terminate")
    def terminate_employee(self, request, pk=None):
        employee = self.get_object()
        profile = get_object_or_404(EmployeeProfile, user=employee)
        serializer = EmployeeTerminationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            profile.terminate(data["termination_type"], data.get("reason"), data.get("last_working_day"))
        except Exception as exc:
            if hasattr(exc, "message_dict"):
                raise ValidationError(exc.message_dict)
            raise
        return Response(MedicareEmployeeSerializer(employee, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="termination-revoke")
    def termination_revoke(self, request, pk=None):
        employee = self.get_object()
        profile = get_object_or_404(EmployeeProfile, user=employee)
        raw = request.data.get("rehired", request.data.get("rehired_status", False))
        rehired = raw is True or str(raw).lower() in ("true", "1", "yes")
        try:
            profile.termination_revoke(rehired)
        except Exception as exc:
            if hasattr(exc, "message_dict"):
                raise ValidationError(exc.message_dict)
            raise
        return Response(MedicareEmployeeSerializer(employee, context=self.get_serializer_context()).data)

class CustomerFilter(django_filters.FilterSet):
    address = django_filters.CharFilter(method="filter_address_exact")
    address__icontains = django_filters.CharFilter(method="filter_address_contains")

    class Meta:
        model = User
        fields = {
            "gender": ["exact", "icontains"],
            "city": ["exact", "icontains"],
            "date_joined": ["gte", "lte", "exact"],
            "is_active": ["exact"],
            "created_by": ["exact"],
            "permanent_address": ["exact", "icontains"],
            "current_address": ["exact", "icontains"],
        }

    def filter_address_exact(self, queryset, name, value):
        return queryset.filter(
            Q(permanent_address=value) | Q(current_address=value)
        )

    def filter_address_contains(self, queryset, name, value):
        return queryset.filter(
            Q(permanent_address__icontains=value) | Q(current_address__icontains=value)
        )


class CustomerViewSet(viewsets.ModelViewSet):
    search_fields = [
        "first_name", "middle_name", "last_name", "email", "mobile_number",
        "emergency_contact_name", "emergency_contact_number",
        "permanent_address", "current_address", "city",
    ]
    filterset_class = CustomerFilter
    ordering_fields = [
        "first_name", "middle_name", "last_name", "email", "mobile_number",
        "emergency_contact", "emergency_contact_name", "emergency_contact_number", "address", "permanent_address",
        "current_address", "city",
        "gender", "date_joined", "is_active", "created_by",
    ]
    ordering = ["first_name"]

    def get_queryset(self):
        queryset = User.objects.customers().filter(is_deleted=False).annotate(
            address=Coalesce("current_address", "permanent_address"),
            emergency_contact=Coalesce("emergency_contact_name", "emergency_contact_number"),
        ).order_by("-id")
        if is_customer_only(self.request.user):
            return queryset.filter(pk=self.request.user.pk)
        return queryset

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        if is_customer_only(self.request.user) and self.action in ("update", "partial_update"):
            for field in ("email", "is_active", "is_deleted", "created_by", "date_joined"):
                if field in serializer.fields:
                    serializer.fields[field].read_only = True
        return serializer

    def get_serializer_class(self):
        if self.action == "create":
            return CustomerRegisterSerializer
        return CustomerListSerializer if self.action == "list" else MedicareUserSerializer

    def get_permissions(self):
        if self.action == "create":
            return [AllowAny()]
        return super().get_permissions()

    def get_throttles(self):
        if self.action == "create":
            return [ScopedRateThrottle()]
        return super().get_throttles()

    throttle_scope = "customer_registration_create"

    def perform_create(self, serializer):
        user = serializer.save()
        customer_group = find_group_ci(ROLE_CUSTOMER)
        if customer_group:
            user.groups.add(customer_group)

    def destroy(self, request, *args, **kwargs):
        user = self.get_object()
        user.soft_delete()
        return Response({"message": "Customer deleted successfully."})

class UserDocumentViewSet(viewsets.ModelViewSet):
    serializer_class = UserDocumentSerializer
    parser_classes = [MultiPartParser, FormParser]
    queryset = UserDocument.objects.select_related("user", "uploaded_by").prefetch_related("files")
    filterset_fields = {
        "user": ["exact"],
        "title": ["exact", "icontains"],
        "uploaded_by": ["exact"],
        "created_at": ["date", "gte", "lte"],
        "updated_at": ["date", "gte", "lte"],
    }
    search_fields = [
        "title", "remarks", "uploaded_by__first_name", "uploaded_by__last_name",
        "uploaded_by__email", "user__first_name", "user__last_name", "user__email",
        "user__mobile_number", "user__employee_profile__employee_id",
    ]
    ordering_fields = ["title", "created_at", "updated_at", "uploaded_by", "user"]
    ordering = ["-created_at"]

    def get_queryset(self):
        queryset = super().get_queryset()
        if is_customer_only(self.request.user):
            return queryset.filter(user=self.request.user)
        return queryset

    def perform_create(self, serializer):
        if is_customer_only(self.request.user) and serializer.validated_data.get("user") != self.request.user:
            raise PermissionDenied("You can only upload documents for your own profile.")
        document = serializer.save(uploaded_by=self.request.user)
        files = self.request.FILES.getlist("files")
        UserDocumentFile.objects.bulk_create([UserDocumentFile(document=document, file=f) for f in files])

    def perform_update(self, serializer):
        if is_customer_only(self.request.user):
            target_user = serializer.validated_data.get("user")
            if target_user is not None and target_user != self.request.user:
                raise PermissionDenied("You can only update documents for your own profile.")
        document = serializer.save()
        files = self.request.FILES.getlist("files")
        UserDocumentFile.objects.bulk_create([UserDocumentFile(document=document, file=f) for f in files])

class StaffForHireViewSet(viewsets.ModelViewSet):
    serializer_class = StaffForHireSerializer
    queryset = StaffForHire.objects.select_related("created_by")
    search_fields = ["staff_name", "vendor_name", "available_for", "language", "skill"]
    filterset_fields = {
        "staff_name": ["exact", "icontains"],
        "vendor_name": ["exact", "icontains"],
        "available_from": ["gte", "lte", "exact"],
        "price": ["gte", "lte"],
        "is_active": ["exact"],
        "is_available": ["exact"],
    }
    ordering_fields = ["price", "available_from", "created_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        queryset = super().get_queryset()
        service = self.request.query_params.get("available_for")
        if service:
            queryset = queryset.filter(available_for__contains=[service])
        return queryset

class BulkEmployeeUploadAPIView(APIView):
    permission_classes = [DynamicModelPermissions, IsTenantSchema]
    permission_model = User
    parser_classes = [MultiPartParser, FormParser]
    MAX_ROWS = 1000

    def post(self, request):
        serializer = BulkEmployeeUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            from openpyxl import load_workbook
            workbook = load_workbook(serializer.validated_data["file"], read_only=True, data_only=True)
        except Exception as exc:
            raise ValidationError({"file": f"Could not read workbook: {exc}"})
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        headers = [str(value or "").strip().lower().replace(" ", "_") for value in next(rows, ())]
        if not headers or "email" not in headers:
            raise ValidationError({"file": "The first row must contain an email column."})
        results = {"created": [], "failed": []}
        for row_number, row in enumerate(rows, start=2):
            if row_number > self.MAX_ROWS + 1:
                raise ValidationError({"file": f"A maximum of {self.MAX_ROWS} employees can be uploaded at once."})
            record = {header: value for header, value in zip(headers, row) if header}
            if not any(value is not None for value in record.values()):
                continue
            email = str(record.get("email") or "").strip().lower()
            try:
                if not email:
                    raise ValueError("email is required")
                with transaction.atomic():
                    if User.objects.filter(email__iexact=email).exists():
                        raise ValueError("email already exists")
                    profile_fields = {key: record[key] for key in (
                        "employee_id", "category", "designation", "grade", "cost_center", "department",
                        "vendor_name", "vendor_phone", "pf_number", "uan_number", "esi_number", "esi_dispensary",
                    ) if key in record and record[key] is not None}
                    first = str(record.get("first_name") or "")
                    last = str(record.get("last_name") or "")
                    user = User.objects.create_user(
                        email=email, password=None, first_name=first, last_name=last,
                        mobile_number=str(record.get("mobile_number") or "") or None,
                        created_by=request.user,
                    )
                    EmployeeProfile.objects.create(user=user, **profile_fields)
                    role_name = normalize_role_name(str(record.get("role") or ROLE_STAFF))
                    if role_name not in EMPLOYEE_ROLE_NAMES:
                        raise ValueError("role must be a staff or manager role")
                    group = find_group_ci(role_name)
                    if group:
                        user.groups.add(group)
                results["created"].append({"row": row_number, "email": email, "id": user.pk})
            except Exception as exc:
                results["failed"].append({"row": row_number, "email": email, "error": str(exc)})
        workbook.close()
        results["summary"] = {"created": len(results["created"]), "failed": len(results["failed"])}
        return Response(results, status=status.HTTP_207_MULTI_STATUS if results["failed"] else status.HTTP_200_OK)
