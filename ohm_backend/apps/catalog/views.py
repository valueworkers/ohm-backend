import json

from django.db import transaction
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters, status, views, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.response import Response

from apps.accounts.permissions import (
    DenyCustomerAccess,
    DynamicModelPermissions,
    IsTenantSchema,
)

from .bulk_import import build_resource_import_template, import_resource_workbook
from .filters import ResourceFilter, ResourceVariantFilter, ServiceFilter, VenueFilter
from .models import Photos, Resource, ResourceVariant, Service, Venue, VenueStock, ResourceCategory, Vendor
from .serializers import (
    EntityAssignUsersSerializer,
    PhotoUploadSerializer,
    PhotosSerializer,
    ResourceBulkImportSerializer,
    ResourceDropdownSerializer,
    ResourceSerializer,
    ResourceVariantSerializer,
    ServiceDropdownSerializer,
    ServiceSerializer,
    VenueDropdownSerializer,
    VenueSerializer,
    VenueStockSerializer,
    ResourceCategorySerializer,
    VendorSerializer,
    ReceiveStockSerializer,
    receive_stock,
)
from .services import EntityAssignmentService, PhotoService
from .price_trends import with_price_trends
from .stock import StockOrderingFilter, with_stock_totals


class XlsxRenderer(BaseRenderer):
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    format = "xlsx"
    charset = None
    render_style = "binary"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, (bytes, bytearray)):
            return data
        return json.dumps(data, default=str).encode("utf-8")


class VenueViewSet(viewsets.ModelViewSet):
    serializer_class = VenueSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filterset_class = VenueFilter
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    search_fields = [
        "name",
        "description",
        "occupancy_types",
        "location__building_name",
        "location__address_line1",
        "location__address_line2",
        "location__locality",
        "location__city",
        "location__state",
        "location__location_type",
    ]
    ordering_fields = ["name", "capacity", "created_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        return Venue.objects.select_related("location").prefetch_related(
            "manager", "staff", "photos"
        ).filter(is_deleted=False)

    def perform_create(self, serializer):
        serializer.save(is_active=True)

    def perform_destroy(self, instance):
        instance.soft_delete()

    @action(detail=True, methods=["get"], url_path="stock-by-venue")
    def stock_by_venue(self, request, pk=None):
        venue = self.get_object()
        stocks = VenueStock.objects.filter(
            venue=venue, resource__is_deleted=False, resource__is_active=True,
        ).select_related("resource", "venue", "variant").order_by("resource_id", "id")
        return Response(VenueStockSerializer(stocks, many=True, context=self.get_serializer_context()).data)

    @action(detail=False, methods=["get"])
    def dropdown(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        serializer = VenueDropdownSerializer(queryset, many=True)
        return Response(serializer.data)


class ServiceViewSet(viewsets.ModelViewSet):
    serializer_class = ServiceSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filterset_class = ServiceFilter
    search_fields = [
        "venue__name", "venue__location__locality", "venue__location__city",
        "name", "service_type", "description", "address", "city", "=contact",
        "website", "tags", "quick_info",
    ]
    ordering_fields = ["name", "created_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        return Service.objects.prefetch_related(
            "manager", "staff", "venue__location", "photos"
        ).filter(is_deleted=False)

    def perform_create(self, serializer):
        serializer.save(is_active=True)

    def perform_destroy(self, instance):
        instance.soft_delete()

    @action(detail=False, methods=["get"])
    def dropdown(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        serializer = ServiceDropdownSerializer(queryset, many=True)
        return Response(serializer.data)


class PublicVenueViewSet(VenueViewSet):
    """Read-only public catalogue endpoint for active venues in this tenant."""

    permission_classes = [AllowAny]
    http_method_names = ["get", "head", "options"]

    def get_queryset(self):
        return Venue.objects.select_related("location").prefetch_related(
            "manager", "staff", "photos"
        ).filter(is_deleted=False, is_active=True)

    @action(detail=False, methods=["get"], url_path="venue_dropdown")
    def venue_dropdown(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        return Response(VenueDropdownSerializer(queryset, many=True).data)


class PublicServiceViewSet(ServiceViewSet):
    """Read-only public catalogue endpoint for active services in this tenant."""

    permission_classes = [AllowAny]
    http_method_names = ["get", "head", "options"]

    def get_queryset(self):
        return Service.objects.prefetch_related(
            "manager", "staff", "venue__location", "photos"
        ).filter(is_deleted=False, is_active=True)

    @action(detail=False, methods=["get"], url_path="service_dropdown")
    def service_dropdown(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        return Response(ServiceDropdownSerializer(queryset, many=True).data)


def receive_requested_stock(request, resource, variant=None):
    payload = request.data.get("receipt")
    if payload is None:
        return
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            raise DRFValidationError({"receipt": "Invalid JSON."})
    if not isinstance(payload, dict):
        raise DRFValidationError({"receipt": "Expected an object."})
    payload = dict(payload)
    if "invoice_file" in request.FILES:
        payload["invoice_file"] = request.FILES["invoice_file"]
    serializer = ReceiveStockSerializer(data=payload)
    serializer.is_valid(raise_exception=True)
    receive_stock(resource, variant, dict(serializer.validated_data))


class ResourceViewSet(viewsets.ModelViewSet):
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, StockOrderingFilter]
    serializer_class = ResourceSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filterset_class = ResourceFilter
    search_fields = ["name", "brand", "category", "description", "address"]
    ordering_fields = [
        "name",
        "brand",
        "category",
        "available_quantity",
        "total_quantity",
        "rent_price_per_unit_per_day",
        "created_at",
    ]
    ordering = ["-created_at"]

    def get_queryset(self):
        return with_price_trends(with_stock_totals(Resource.objects.select_related("service").prefetch_related(
            "photos", "variants", "venues"
        ).filter(is_deleted=False)))

    @transaction.atomic
    def perform_create(self, serializer):
        resource = serializer.save()
        receive_requested_stock(self.request, resource)

    @transaction.atomic
    def perform_update(self, serializer):
        resource = serializer.save()
        receive_requested_stock(self.request, resource)
        if self.request.data.get("receipt") is not None:
            for field in ("_previous_price", "_current_price"):
                if hasattr(resource, field):
                    delattr(resource, field)

    def perform_destroy(self, instance):
        instance.soft_delete()

    @action(detail=True, methods=["get"], url_path="stock-by-venue")
    def stock_by_venue(self, request, pk=None):
        resource = self.get_object()
        stocks = VenueStock.objects.filter(resource=resource).select_related("resource", "venue", "variant")
        return Response(VenueStockSerializer(stocks, many=True, context=self.get_serializer_context()).data)

    @action(detail=False, methods=["get"])
    def dropdown(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        serializer = ResourceDropdownSerializer(queryset, many=True)
        return Response(serializer.data)

    @action(
        detail=False,
        methods=["post"],
        url_path="bulk-import",
        parser_classes=[MultiPartParser, FormParser],
        permission_classes=[DynamicModelPermissions, IsTenantSchema, DenyCustomerAccess],
    )
    def bulk_import(self, request):
        """Import resources, inventory, and patient daily usage from an Excel workbook."""
        serializer = ResourceBulkImportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        result = import_resource_workbook(
            data["file"],
            user=request.user,
            default_category=data.get("category", "Consumables"),
            venue=data.get("venue"),
            service=data.get("service"),
            import_usage=data.get("import_usage", True),
            dry_run=data.get("dry_run", False),
        )
        has_failures = bool(result["resources"]["failed"] or result["usage"]["failed"])
        return Response(
            result,
            status=status.HTTP_207_MULTI_STATUS if has_failures else status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["get"],
        url_path="bulk-import-template",
        permission_classes=[DynamicModelPermissions, IsTenantSchema, DenyCustomerAccess],
        renderer_classes=[XlsxRenderer, JSONRenderer],
    )
    def bulk_import_template(self, request):
        """Download a starter .xlsx template matching the consumable & usage import format."""
        content = build_resource_import_template()
        response = HttpResponse(
            content,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = 'attachment; filename="resource_bulk_import_template.xlsx"'
        return response


class ResourceVariantViewSet(viewsets.ModelViewSet):
    permission_model = ResourceVariant
    serializer_class = ResourceVariantSerializer
    filterset_class = ResourceVariantFilter
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, StockOrderingFilter]
    search_fields = ["resource__name", "resource__brand", "resource__category"]
    ordering_fields = ["price", "compare_at_price", "available_quantity", "total_quantity", "id"]
    ordering = ["id"]

    @transaction.atomic
    def perform_create(self, serializer):
        variant = serializer.save()
        receive_requested_stock(self.request, variant.resource, variant)

    @transaction.atomic
    def perform_update(self, serializer):
        variant = serializer.save()
        receive_requested_stock(self.request, variant.resource, variant)

    def _get_parent_resource(self):
        resource_pk = self.kwargs.get("resource_pk")
        if resource_pk is None:
            return None
        if not hasattr(self, "_cached_parent_resource"):
            self._cached_parent_resource = get_object_or_404(
                Resource, pk=resource_pk, is_deleted=False
            )
        return self._cached_parent_resource

    def get_queryset(self):
        qs = ResourceVariant.objects.select_related("resource").filter(
            resource__is_deleted=False
        )
        parent = self._get_parent_resource()
        if parent is not None:
            qs = qs.filter(resource=parent)
        return with_stock_totals(qs, variant=True)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        parent = self._get_parent_resource()
        if parent is not None:
            context["parent_resource"] = parent
        return context


class PhotoViewSet(viewsets.GenericViewSet):
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    queryset = Photos.objects.all()
    serializer_class = PhotosSerializer

    @action(detail=False, methods=["post"], url_path="upload")
    def upload(self, request):
        serializer = PhotoUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        entity_type = serializer.validated_data["entity_type"]
        object_id = serializer.validated_data["object_id"]
        image = serializer.validated_data["image"]
        is_primary = serializer.validated_data.get("is_primary", False)

        try:
            model_cls, _ = PhotoService.get_model_and_content_type(entity_type)
            model_cls.objects.get(id=object_id)
        except Exception:
            return Response(
                {"detail": f"{entity_type.capitalize()} with id {object_id} not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        photo, _ = PhotoService.attach_photo(
            entity_type=entity_type,
            object_id=object_id,
            image_file=image,
            is_primary=is_primary,
        )
        return Response(PhotosSerializer(photo, context={"request": request}).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["patch"], url_path="set-primary")
    def set_primary(self, request, pk=None):
        photo = self.get_object()
        updated_photo = PhotoService.set_primary(photo.id)
        return Response(PhotosSerializer(updated_photo, context={"request": request}).data)

    def destroy(self, request, pk=None):
        photo = self.get_object()
        PhotoService.delete_photo(photo.id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class EntityAssignUsersAPI(views.APIView):
    def get_permission_model(self):
        entity_type = (self.kwargs.get("entity_type") or "").lower()
        model_cls = EntityAssignmentService.ENTITY_MODELS.get(entity_type)
        if not model_cls:
            raise DRFValidationError({"error": f"Invalid entity type '{entity_type}'."})
        return model_cls

    def post(self, request, entity_type):
        serializer = EntityAssignUsersSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        entity_id = serializer.validated_data["entity_id"]
        employee_ids = serializer.validated_data["employee_ids"]

        try:
            result = EntityAssignmentService.assign_users(entity_type, entity_id, employee_ids)
            return Response({
                "message": f"Employees assigned successfully to {entity_type}.",
                **result,
            }, status=status.HTTP_200_OK)

        except ValidationError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, entity_type):
        serializer = EntityAssignUsersSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        entity_id = serializer.validated_data["entity_id"]
        employee_ids = serializer.validated_data["employee_ids"]

        try:
            result = EntityAssignmentService.unassign_users(entity_type, entity_id, employee_ids)
            return Response({
                "message": f"Employees unassigned successfully from {entity_type}.",
                **result,
            }, status=status.HTTP_200_OK)

        except ValidationError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class ResourceCategoryViewSet(viewsets.ModelViewSet):
    queryset = ResourceCategory.objects.all().order_by("name")
    serializer_class = ResourceCategorySerializer


class VendorViewSet(viewsets.ModelViewSet):
    queryset = Vendor.objects.all().order_by("name")
    serializer_class = VendorSerializer
