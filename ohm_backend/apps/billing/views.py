"""
apps/billing/views.py
─────────────────────
API views for the billing, quotation, order, and invoice domain.
"""

from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import CharField, Count, DateTimeField, IntegerField, Max, Min, Prefetch, Q, Sum
from django.db.models.functions import Cast, Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .constants import BookingEntity, BookingStatus, MANUAL_STATUS_TRANSITIONS, PAYMENT_METHOD_NORMALIZE

from .models import (
    ContactBooking,
    Invoice,
    Location,
    Package,
    Patient,
    PatientDocument,
    PatientDocumentFile,
    Payment,
    PrimaryOrder,
    Quote,
    QuoteTaxSettings,
    SecondaryOrder,
    TernaryOrder,
)
from .serializers import (
    InvoiceCompatibilitySerializer,
    InvoiceSerializer,
    ContactBookingSerializer,
    LocationSerializer,
    MonthAvailabilityRequestSerializer,
    MonthAvailabilityResponseSerializer,
    PackageSerializer,
    PatientSerializer,
    PatientDocumentSerializer,
    PaymentSerializer,
    PrimaryOrderCreateSerializer,
    PrimaryOrderSerializer,
    PrimaryOrderUpdateSerializer,
    QuoteSerializer,
    QuoteTaxSettingsSerializer,
    SendEmailSerializer,
    SecondaryOrderSerializer,
    TernaryOrderCreateSerializer,
    TernaryOrderSerializer,
)
from .filters import PatientFilter
from .services import (
    create_invoice_from_quote,
    issue_invoice,
    recalculate_quote,
    record_payment,
    respond_to_quote,
    revise_quote,
    send_invoice_email,
    send_quote,
    void_invoice,
)
from .utils import DateParser, MonthAvailabilityChecker, SecondaryOrderHelper


class BookingAccessPermission(permissions.BasePermission):
    """Customers can manage their own primary bookings; staff manage bookings and periods."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        user = request.user
        if request.method in permissions.SAFE_METHODS:
            return True
        if user.is_superuser or getattr(user, "is_owner", False) or getattr(user, "is_manager", False):
            return True
        return bool(
            isinstance(view, PrimaryOrderViewSet)
            and getattr(user, "primary_role", None) == "Customer"
            and getattr(obj, "user_id", None) == user.pk
            and request.method in ("PUT", "PATCH")
        )


class BookingStaffWritePermission(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user and user.is_authenticated
            and (request.method in permissions.SAFE_METHODS or user.is_superuser
                 or getattr(user, "is_owner", False) or getattr(user, "is_manager", False))
        )


# ---------------------------------------------------------------------------
# Quotation ViewSets
# ---------------------------------------------------------------------------

class LocationViewSet(viewsets.ModelViewSet):
    """Manage care locations inside the active tenant schema."""

    queryset = Location.objects.select_related("user").all()
    serializer_class = LocationSerializer
    filterset_fields = ("user", "user__first_name", "user__email", "user__mobile_number", "location_type", "city", "state")
    search_fields = (
        "user__first_name", "=user__email", "=user__mobile_number",
        "building_name", "address_line1", "locality", "city", "state", "=postal_code",
    )
    ordering = ("-id",)


class ContactBookingViewSet(viewsets.ModelViewSet):
    queryset = ContactBooking.objects.select_related(
        "patient", "booked_by", "service"
    )
    serializer_class = ContactBookingSerializer

    def perform_create(self, serializer):
        serializer.save(booked_by=self.request.user)


class PackageViewSet(viewsets.ModelViewSet):
    """Manage care packages inside the active tenant schema."""

    queryset = Package.objects.select_related("owner", "content_type").all()
    serializer_class = PackageSerializer
    filterset_fields = ("owner", "content_type", "object_id", "package_type", "period", "is_active")
    search_fields = ("name", "description")
    ordering_fields = ("created_at", "price", "name", "registration_fees")
    ordering = ("-created_at",)


class PatientDocumentViewSet(viewsets.ModelViewSet):
    """Manage patient documents and uploaded files inside the active tenant schema."""

    serializer_class = PatientDocumentSerializer
    queryset = PatientDocument.objects.select_related("patient", "uploaded_by").prefetch_related("files")
    parser_classes = (MultiPartParser, FormParser)
    filterset_fields = {
        "patient": ["exact"],
        "title": ["exact", "icontains"],
        "uploaded_by": ["exact"],
        "created_at": ["date", "gte", "lte"],
        "updated_at": ["date", "gte", "lte"],
    }
    search_fields = (
        "title", "remarks", "uploaded_by__first_name", "uploaded_by__last_name",
        "uploaded_by__email", "patient__first_name", "patient__last_name",
        "patient__email", "patient__phone", "patient__patient_id",
    )
    ordering_fields = ("title", "created_at", "updated_at", "uploaded_by", "patient")
    ordering = ("-created_at",)

    def perform_create(self, serializer):
        document = serializer.save(uploaded_by=self.request.user)
        files = self.request.FILES.getlist("files")
        PatientDocumentFile.objects.bulk_create(
            [PatientDocumentFile(document=document, file=file) for file in files]
        )

    def perform_update(self, serializer):
        document = serializer.save()
        files = self.request.FILES.getlist("files")
        PatientDocumentFile.objects.bulk_create(
            [PatientDocumentFile(document=document, file=file) for file in files]
        )


class PatientViewSet(viewsets.ModelViewSet):
    serializer_class = PatientSerializer
    filterset_class = PatientFilter
    search_fields = [
        "=id",
        "patient_id",
        "first_name",
        "last_name",
        "=email",
        "=phone",
    ]
    ordering_fields = [
        "id",
        "patient_id_num",
        "first_name",
        "last_name",
        "email",
        "phone",
        "address",
        "age",
        "emergency_contact",
        "emergency_phone",
        "emergency_contact_2",
        "emergency_phone_2",
        "gender",
        "onboading_date",
        "is_deleted",
        "is_active",
        "location_type",
        "emr_count",
        "affiliate",
        "source",
        "referred_by",
        "is_probono",
    ]
    ordering = ["first_name", "last_name"]

    def get_queryset(self):
        user = self.request.user
        if user.is_superuser or user.is_owner:
            queryset = Patient.objects.all()
        else:
            queryset = Patient.objects.filter(registered_by=user)

        return queryset.annotate(
            emr_count=Count("documents", distinct=True),
            location_type=Max("primaryorder__booking_type"),
            booking_locality=Coalesce(
                Max("primaryorder__secondary_orders__venue__location__locality"),
                Max(Cast("primaryorder__secondary_orders__client_address", CharField())),
                output_field=CharField(),
            ),
            onboading_date=Coalesce(
                Min("primaryorder__start_datetime"),
                "registration_date",
                output_field=DateTimeField(),
            ),
            patient_id_num=Cast("patient_id", IntegerField()),
        )

    def perform_create(self, serializer):
        serializer.save(registered_by=self.request.user, is_active=True)

    def perform_destroy(self, instance):
        if hasattr(instance, "soft_delete"):
            instance.soft_delete()
        else:
            instance.delete()

    @action(detail=True, methods=["patch"], url_path="active-status")
    def active_status(self, request, pk=None):
        patient = self.get_object()
        is_active = request.data.get("is_active")
        if not isinstance(is_active, bool):
            return Response(
                {"detail": "'is_active' (boolean) is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        patient.is_active = is_active
        patient.save(update_fields=["is_active", "updated_at"])
        return Response({"status": patient.is_active}, status=status.HTTP_200_OK)

    @action(detail=False, methods=["get"])
    def patient_dropdown(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        queryset = queryset.select_related("registered_by").only(
            "id",
            "first_name",
            "last_name",
            "phone",
            "registered_by__id",
            "registered_by__first_name",
            "registered_by__last_name",
        )
        data = [
            {
                "id": patient.id,
                "name": patient.get_full_name(),
                "phone": patient.phone,
                "registered_by": (
                    patient.registered_by.get_full_name()
                    if patient.registered_by_id
                    else None
                ),
            }
            for patient in queryset
        ]
        return Response(data, status=status.HTTP_200_OK)


class PrimaryOrderViewSet(viewsets.ModelViewSet):
    """Manage patient bookings and their nested billing periods."""

    permission_classes = (BookingAccessPermission,)
    search_fields = (
        "patient__id", "patient__patient_id", "=patient__phone", "=patient__email",
        "patient__first_name", "patient__last_name",
    )
    filterset_fields = ("patient", "booking_type", "booking_entity", "status")
    ordering_fields = (
        "id", "order_id", "booking_entity", "booking_type", "status",
        "patient__first_name", "user__email", "total_bill",
        "venue", "service", "package", "client_address",
        "start_datetime", "end_datetime", "auto_continue", "discount_amount",
        "premium_amount", "created_at",
    )
    ordering = ("-created_at",)

    @staticmethod
    def _assert_status_transition(current, new_status):
        if current == new_status:
            return
        if new_status not in MANUAL_STATUS_TRANSITIONS.get(current, ()):
            raise serializers.ValidationError({"status": f"Cannot change status from {current} to {new_status}."})

    @staticmethod
    def _sync_booking_invoices(order):
        invoice_statuses = (BookingStatus.UNFULFILLED, BookingStatus.PARTIALLY_FULFILLED, BookingStatus.FULFILLED)
        for secondary in order.secondary_orders.select_related("primary_order").prefetch_related("ternary_orders"):
            if secondary.status in invoice_statuses or secondary.invoices.exists():
                Invoice.create_or_update_for_secondary(secondary)
            for ternary in secondary.ternary_orders.all():
                if ternary.status in invoice_statuses or ternary.invoices.exists():
                    Invoice.create_or_update_for_ternary(ternary)

    def _base_queryset(self):
        return PrimaryOrder.objects.select_related("patient", "user").annotate(
            venue=Min("secondary_orders__venue__name"),
            service=Min("secondary_orders__service__name"),
            package=Min("secondary_orders__package__name"),
            client_address=Min(Cast("secondary_orders__client_address", CharField())),
        ).prefetch_related(
            Prefetch("secondary_orders", queryset=SecondaryOrder.objects.select_related(
                "package", "venue", "service"
            ).prefetch_related("ternary_orders__package", "ternary_orders__service", "ternary_orders__venue"))
        )

    def get_queryset(self):
        qs = self._base_queryset()
        user = self.request.user
        if getattr(user, "primary_role", None) == "Customer":
            qs = qs.filter(user=user)
        params = self.request.query_params
        if params.get("package"):
            qs = qs.filter(secondary_orders__package_id=params["package"]).distinct()
        if params.get("start_date"):
            qs = qs.filter(start_datetime__gte=params["start_date"])
        if params.get("end_date"):
            qs = qs.filter(end_datetime__lte=params["end_date"])
        now = timezone.now()
        if params.get("upcoming"):
            qs = qs.filter(start_datetime__gt=now)
        if params.get("ongoing"):
            qs = qs.filter(start_datetime__lte=now, end_datetime__gte=now)
        if params.get("past_order"):
            qs = qs.filter(end_datetime__lt=now)
        return qs

    def get_serializer_class(self):
        if self.action == "create":
            return PrimaryOrderCreateSerializer
        if self.action in ("update", "partial_update"):
            return PrimaryOrderUpdateSerializer
        return PrimaryOrderSerializer

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = PrimaryOrderCreateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        package = data.pop("package")
        venue = data.pop("venue", None)
        service = data.pop("service", None)
        client_address = data.pop("client_address", None)
        raw_dates = data.get("raw_dates")
        try:
            parsed_dates = DateParser.parse_dates(package.period, raw_dates) if raw_dates else None
        except ValidationError as exc:
            raise serializers.ValidationError(getattr(exc, "message_dict", exc.messages)) from exc
        if parsed_dates is not None:
            data["start_datetime"], data["end_datetime"] = DateParser.extract_datetime_bounds(package.period, parsed_dates)
        if data.get("start_datetime") and data.get("end_datetime") and data["start_datetime"] >= data["end_datetime"]:
            raise serializers.ValidationError({"end_datetime": "End datetime must be after start datetime."})
        data["booking_entity"] = BookingEntity.VENUE if venue else BookingEntity.SERVICE
        data["booking_type"] = package.package_type
        data["status"] = BookingStatus.LOBBY
        order = PrimaryOrder.objects.create(user=request.user, **data)
        patient = order.patient
        if not patient.is_registration_fees_paid and package.registration_fees > 0:
            SecondaryOrder.objects.create(
                primary_order=order, package=package, venue=venue, service=service,
                client_address=client_address, booking_type=package.package_type,
                start_datetime=order.start_datetime, end_datetime=order.start_datetime,
                subtotal=package.registration_fees, is_registration_fee=True, status=BookingStatus.LOBBY,
                status_locked=True,
            )
        if parsed_dates is not None:
            order.generate_secondary_from_random_dates(
                parsed_dates, package=package, service=service, venue=venue,
                client_address=client_address, booking_type=package.package_type,
                secondary_status=BookingStatus.LOBBY,
            )
        else:
            order.generate_secondary_full_range_dates(
                package=package, service=service, venue=venue,
                client_address=client_address, booking_type=package.package_type,
                secondary_status=BookingStatus.LOBBY,
            )
        order = self._base_queryset().get(pk=order.pk)
        return Response(PrimaryOrderSerializer(order, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        order = self.get_object()
        serializer = PrimaryOrderUpdateSerializer(order, data=request.data, partial=kwargs.pop("partial", False), context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        package = data.pop("package", None)
        venue = data.pop("venue", None)
        service = data.pop("service", None)
        client_address = data.pop("client_address", None)
        raw_dates = data.get("raw_dates", order.raw_dates)
        latest = order.secondary_orders.filter(is_registration_fee=False).select_related("package", "venue", "service").order_by("-end_datetime").first()
        package = package or (latest.package if latest else None)
        if package and raw_dates:
            try:
                parsed = DateParser.parse_dates(package.period, raw_dates)
                data["start_datetime"], data["end_datetime"] = DateParser.extract_datetime_bounds(package.period, parsed)
            except ValidationError as exc:
                raise serializers.ValidationError(getattr(exc, "message_dict", exc.messages)) from exc
        for key, value in data.items():
            setattr(order, key, value)
        if order.start_datetime and order.end_datetime and order.start_datetime >= order.end_datetime:
            raise serializers.ValidationError({"end_datetime": "End datetime must be after start datetime."})
        order.save()
        if package:
            venue = venue if venue is not None else (latest.venue if latest else None)
            service = service if service is not None else (latest.service if latest else None)
            client_address = client_address if client_address is not None else (latest.client_address if latest else None)
            try:
                parsed = DateParser.parse_dates(package.period, raw_dates) if raw_dates else None
            except ValidationError as exc:
                raise serializers.ValidationError(getattr(exc, "message_dict", exc.messages)) from exc
            if parsed is not None:
                order.generate_secondary_from_random_dates(parsed, package=package, service=service, venue=venue, client_address=client_address, booking_type=package.package_type, prune=True)
            else:
                order.generate_secondary_full_range_dates(package=package, service=service, venue=venue, client_address=client_address, booking_type=package.package_type, prune=True)
        order = self._base_queryset().get(pk=order.pk)
        self._sync_booking_invoices(order)
        return Response(PrimaryOrderSerializer(order, context=self.get_serializer_context()).data)

    @action(detail=False, methods=("get",))
    def by_venue(self, request):
        return Response(PrimaryOrderSerializer(self.filter_queryset(self.get_queryset().filter(booking_entity=BookingEntity.VENUE)), many=True, context=self.get_serializer_context()).data)

    @action(detail=False, methods=("get",))
    def by_service(self, request):
        return Response(PrimaryOrderSerializer(self.filter_queryset(self.get_queryset().filter(booking_entity=BookingEntity.SERVICE)), many=True, context=self.get_serializer_context()).data)

    @action(detail=True, methods=("get",))
    def order_info(self, request, pk=None):
        return Response(PrimaryOrderSerializer(self.get_object(), context=self.get_serializer_context()).data)

    @action(detail=True, methods=("patch",))
    @transaction.atomic
    def change_status(self, request, pk=None):
        order = self.get_object()
        if not (request.user.is_superuser or getattr(request.user, "is_owner", False) or getattr(request.user, "is_manager", False)):
            return Response({"detail": "You do not have permission to change booking status."}, status=status.HTTP_403_FORBIDDEN)
        new_status = request.data.get("status")
        if new_status not in BookingStatus.values:
            return Response({"status": "A valid status is required."}, status=status.HTTP_400_BAD_REQUEST)
        secondary_id = request.data.get("secondary_order_id")
        ternary_id = request.data.get("ternary_order_id")
        target = order
        if secondary_id:
            target = get_object_or_404(SecondaryOrder, pk=secondary_id, primary_order=order)
        if ternary_id:
            target = get_object_or_404(TernaryOrder, pk=ternary_id, secondary_order__primary_order=order)
        self._assert_status_transition(target.status, new_status)
        target.status = new_status
        target.status_locked = True
        target.save(update_fields=("status", "status_locked"))
        SecondaryOrderHelper.cascade_status_change(order, new_status, specific_secondary_id=secondary_id, specific_ternary_id=ternary_id)
        order.refresh_from_secondaries()
        self._sync_booking_invoices(order)
        return Response({
            "message": "Status updated successfully.",
            "order_id": target.pk,
            "new_status": new_status,
        })

    @action(detail=True, methods=("post",), url_path="create-ternary-service")
    @transaction.atomic
    def add_ternary_service(self, request, pk=None):
        order = self.get_object()
        if not (request.user.is_superuser or getattr(request.user, "is_owner", False) or getattr(request.user, "is_manager", False)):
            return Response({"detail": "You do not have permission to add services to this booking."}, status=status.HTTP_403_FORBIDDEN)
        create_serializer = TernaryOrderCreateSerializer(data=request.data, context=self.get_serializer_context())
        create_serializer.is_valid(raise_exception=True)
        values = create_serializer.validated_data
        try:
            secondary = SecondaryOrderHelper.get_matching_secondary_order(order, values["start_datetime"], values["end_datetime"])
        except SecondaryOrder.DoesNotExist as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if values["start_datetime"] < secondary.start_datetime or values["end_datetime"] > secondary.end_datetime:
            raise serializers.ValidationError({"start_datetime": "Service dates must fall within the secondary order range."})
        ternary = create_serializer.save(secondary_order=secondary)
        secondary.recalculate_subtotal()
        if secondary.invoices.exists():
            Invoice.create_or_update_for_secondary(secondary)
        return Response(TernaryOrderSerializer(ternary, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=("patch", "post"), url_path="update-ternary-service")
    @transaction.atomic
    def update_ternary_service(self, request, pk=None):
        order = self.get_object()
        if not (request.user.is_superuser or getattr(request.user, "is_owner", False) or getattr(request.user, "is_manager", False)):
            return Response({"detail": "You do not have permission to update services on this booking."}, status=status.HTTP_403_FORBIDDEN)
        try:
            ternary = TernaryOrder.objects.select_related("secondary_order", "package", "venue", "service").get(
                pk=request.data.get("ternary_order_id"), secondary_order__primary_order=order
            )
        except (TernaryOrder.DoesNotExist, ValueError, TypeError):
            return Response({"detail": "Service was not found under this booking."}, status=status.HTTP_404_NOT_FOUND)
        payload = request.data.copy()
        payload.pop("ternary_order_id", None)
        serializer = TernaryOrderCreateSerializer(ternary, data=payload, partial=True, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        start = values.get("start_datetime", ternary.start_datetime)
        end = values.get("end_datetime", ternary.end_datetime)
        try:
            new_secondary = SecondaryOrderHelper.get_matching_secondary_order(order, start, end)
        except SecondaryOrder.DoesNotExist as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if start < new_secondary.start_datetime or end > new_secondary.end_datetime:
            raise serializers.ValidationError({"start_datetime": "Service dates must fall within the secondary order range."})
        old_secondary = ternary.secondary_order
        package_changed = "package" in values
        for name, value in values.items():
            setattr(ternary, name, value)
        ternary.secondary_order = new_secondary
        ternary.status = BookingStatus.MODIFIED if package_changed else BookingStatus.RESCHEDULED
        ternary.status_locked = True
        ternary.save(skip_auto_status=True)
        new_secondary.recalculate_subtotal()
        if old_secondary.pk != new_secondary.pk:
            old_secondary.recalculate_subtotal()
        return Response(TernaryOrderSerializer(ternary, context=self.get_serializer_context()).data)


class SecondaryOrderViewSet(viewsets.ModelViewSet):
    """Manage individual billing periods and their service line items."""

    serializer_class = SecondaryOrderSerializer
    permission_classes = (BookingStaffWritePermission,)
    filterset_fields = {
        "primary_order": ["exact"],
        "primary_order__patient": ["exact"],
        "status": ["exact", "in"],
        "start_datetime": ["exact", "gte", "lte"],
        "end_datetime": ["exact", "gte", "lte"],
        "is_registration_fee": ["exact"],
    }
    search_fields = (
        "order_id", "primary_order__order_id", "primary_order__patient__first_name",
        "primary_order__patient__last_name", "primary_order__patient__patient_id",
        "primary_order__service__name", "primary_order__package__name",
        "primary_order__venue__name", "primary_order__venue__location__locality",
    )
    ordering_fields = ("start_datetime", "end_datetime", "status", "subtotal", "created_at")

    def get_queryset(self):
        qs = SecondaryOrder.objects.select_related("primary_order__patient", "primary_order__user", "package", "venue", "service").prefetch_related("ternary_orders__package", "ternary_orders__venue", "ternary_orders__service")
        if getattr(self.request.user, "primary_role", None) == "Customer":
            qs = qs.filter(primary_order__user=self.request.user)
        params = self.request.query_params
        if params.get("from"):
            qs = qs.filter(end_datetime__gte=params["from"])
        if params.get("to"):
            qs = qs.filter(start_datetime__lte=params["to"])
        return qs

    def perform_create(self, serializer):
        obj = serializer.save()
        if obj.primary_order_id:
            obj.primary_order.refresh_from_secondaries(sync_dates=True)
        self._sync_order_invoices(obj)

    def perform_update(self, serializer):
        obj = serializer.save()
        if serializer.validated_data.get("status"):
            SecondaryOrderHelper.cascade_status_change(
                obj.primary_order,
                obj.status,
                specific_secondary_id=obj.pk,
            )
        if obj.primary_order_id:
            obj.primary_order.refresh_from_secondaries(sync_dates=True)
            self._sync_order_invoices(obj)

    @staticmethod
    def _sync_order_invoices(secondary):
        invoice_statuses = (BookingStatus.UNFULFILLED, BookingStatus.PARTIALLY_FULFILLED, BookingStatus.FULFILLED)
        if secondary.primary_order_id and (secondary.status in invoice_statuses or secondary.invoices.exists()):
            Invoice.create_or_update_for_secondary(secondary)
        for ternary in secondary.ternary_orders.all():
            if secondary.primary_order_id and (ternary.status in invoice_statuses or ternary.invoices.exists()):
                Invoice.create_or_update_for_ternary(ternary)

    def perform_destroy(self, instance):
        if instance.is_registration_fee:
            raise serializers.ValidationError("Registration-fee rows cannot be deleted.")
        if instance.ternary_orders.exists():
            raise serializers.ValidationError("Move or remove service line items before deleting this period.")
        primary = instance.primary_order
        instance.delete()
        if primary:
            primary.refresh_from_secondaries(sync_dates=True)


class PatientMonthAvailabilityView(APIView):
    permission_classes = (permissions.IsAuthenticated,)
    def get(self, request, *args, **kwargs):
        return self._handle(request.query_params)

    def post(self, request, *args, **kwargs):
        return self._handle(request.data)

    def _handle(self, data):
        serializer = MonthAvailabilityRequestSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        patient = get_object_or_404(Patient, pk=values["patient_id"])
        user = self.request.user
        if getattr(user, "primary_role", None) == "Customer" and not PrimaryOrder.objects.filter(
            patient=patient, user=user
        ).exists():
            return Response({"detail": "Patient was not found."}, status=status.HTTP_404_NOT_FOUND)
        result = MonthAvailabilityChecker(
            patient_id=values["patient_id"], month=values["month"], year=values["year"],
            exclude_order_id=values.get("exclude_order_id"),
        ).check()
        return Response(MonthAvailabilityResponseSerializer(result).data)


class LobbyOrderViewSet(PrimaryOrderViewSet):
    """Bookings with periods awaiting approval or on hold."""

    def get_queryset(self):
        return super().get_queryset().filter(secondary_orders__status__in=(BookingStatus.LOBBY, BookingStatus.HOLD)).distinct()

    @action(detail=True, methods=("post",), url_path="bulk-action")
    @transaction.atomic
    def bulk_action(self, request, pk=None):
        order = self.get_object()
        if not (request.user.is_superuser or getattr(request.user, "is_owner", False) or getattr(request.user, "is_manager", False)):
            return Response({"detail": "You do not have permission to process lobby bookings."}, status=status.HTTP_403_FORBIDDEN)
        ids = request.data.get("ids", [])
        action_name = request.data.get("action")
        choices = {"APPROVE": BookingStatus.BOOKED, "REJECT": BookingStatus.CANCELLED, "HOLD": BookingStatus.HOLD}
        if action_name not in choices or not isinstance(ids, list) or not ids:
            return Response({"detail": "Provide ids and a valid action (APPROVE, REJECT, HOLD)."}, status=status.HTTP_400_BAD_REQUEST)
        rows = order.secondary_orders.filter(pk__in=ids).exclude(is_registration_fee=True)
        if not rows.exists():
            return Response({"detail": "No matching secondary orders found."}, status=status.HTTP_404_NOT_FOUND)
        for row in rows:
            self._assert_status_transition(row.status, choices[action_name])
        matched_ids = list(rows.values_list("pk", flat=True))
        rows.update(status=choices[action_name], status_locked=True, updated_at=timezone.now())
        for row_id in matched_ids:
            SecondaryOrderHelper.cascade_status_change(
                order,
                choices[action_name],
                specific_secondary_id=row_id,
            )
        order.refresh_from_secondaries()
        self._sync_booking_invoices(order)
        return Response(PrimaryOrderSerializer(order, context=self.get_serializer_context()).data)


class QuoteTaxSettingsViewSet(viewsets.ModelViewSet):
    queryset = QuoteTaxSettings.objects.all()
    serializer_class = QuoteTaxSettingsSerializer


class QuoteViewSet(viewsets.ModelViewSet):
    queryset = Quote.objects.prefetch_related("lines", "events").select_related(
        "patient", "created_by", "venue", "service", "resource"
    )
    serializer_class = QuoteSerializer
    filterset_fields = ("status", "booking_entity", "company", "state", "patient")
    search_fields = ("number", "company", "buyer_email", "gstin", "patient__first_name", "patient__last_name")

    @action(detail=True, methods=["post"])
    def send(self, request, pk=None):
        """Send this quote to the client by email."""
        quote = self.get_object()
        quote = send_quote(quote, user=request.user)
        return Response(self.get_serializer(quote).data)

    @action(detail=True, methods=["post"])
    def send_test(self, request, pk=None):
        """Send a test email for this quote to specified recipients."""
        serializer = SendEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        quote = self.get_object()
        quote = send_quote(
            quote,
            user=request.user,
            test_recipients=serializer.validated_data.get("recipients"),
        )
        return Response(self.get_serializer(quote).data)

    @action(detail=True, methods=["post"])
    def revise(self, request, pk=None):
        """Create a new revision of this quote."""
        quote = self.get_object()
        revised = revise_quote(quote, user=request.user)
        return Response(self.get_serializer(revised).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def recalculate(self, request, pk=None):
        """Recalculate GST line items and totals."""
        quote = self.get_object()
        quote = recalculate_quote(quote)
        return Response(self.get_serializer(quote).data)

    @action(detail=True, methods=["post"])
    def convert_to_invoice(self, request, pk=None):
        """Convert this quotation into a formal Invoice."""
        quote = self.get_object()
        issue_now = request.data.get("issue_now", False)
        invoice = create_invoice_from_quote(quote, issue_now=bool(issue_now))
        return Response(InvoiceCompatibilitySerializer(invoice).data, status=status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# Invoice & Payment ViewSets
# ---------------------------------------------------------------------------

class InvoiceViewSet(viewsets.ModelViewSet):
    queryset = Invoice.objects.select_related(
        "patient", "user", "quote", "secondary_order", "ternary_order",
        "secondary_order__primary_order", "secondary_order__venue__location",
        "ternary_order__secondary_order__primary_order",
        "ternary_order__secondary_order__venue__location", "ternary_order__venue__location",
        "venue", "service", "resource"
    ).prefetch_related("items", "payments")
    serializer_class = InvoiceCompatibilitySerializer
    filterset_fields = {
        "status": ["exact", "in"],
        "invoice_type_tag": ["exact"],
        "booking_entity": ["exact"],
        "is_interstate": ["exact"],
        "patient": ["exact"],
        "user": ["exact"],
        "patient__first_name": ["exact", "icontains"],
        "patient__last_name": ["exact", "icontains"],
        "period_start": ["gte", "lte"],
        "period_end": ["gte", "lte"],
        "issue_date": ["exact", "gte", "lte"],
        "due_date": ["exact", "gte", "lte", "isnull"],
        "total_amount": ["exact", "gte", "lte"],
        "remaining_amount": ["exact", "gte", "lte"],
        "secondary_order__booking_type": ["exact"],
        "ternary_order__booking_type": ["exact"],
    }
    search_fields = (
        "invoice_number", "customer_name", "buyer_email", "gstin",
        "patient__first_name", "patient__last_name", "user__first_name",
        "user__last_name", "user__email",
    )
    ordering_fields = (
        "user", "patient", "patient__first_name", "patient__last_name",
        "created_at", "period_start", "period_end", "issue_date", "due_date",
        "status", "total_amount", "paid_amount", "remaining_amount",
    )
    ordering = ("-issue_date",)

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update"):
            return InvoiceSerializer
        return InvoiceCompatibilitySerializer

    def create(self, request, *args, **kwargs):
        serializer = InvoiceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        response_serializer = InvoiceCompatibilitySerializer(
            serializer.instance, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = InvoiceSerializer(
            instance, data=request.data, partial=partial, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        if getattr(instance, "_prefetched_objects_cache", None):
            instance._prefetched_objects_cache = {}
        response_serializer = InvoiceCompatibilitySerializer(
            serializer.instance, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    @action(detail=True, methods=["post"])
    def issue(self, request, pk=None):
        """Issue a draft invoice."""
        invoice = self.get_object()
        invoice = issue_invoice(invoice)
        return Response(InvoiceCompatibilitySerializer(invoice).data)

    @action(detail=True, methods=["post"], url_path="raise")
    def raise_invoice(self, request, pk=None):
        """Alias for issue to match platform invoice conventions."""
        return self.issue(request, pk=pk)

    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        """Mark an invoice as VOID."""
        invoice = self.get_object()
        invoice = void_invoice(invoice)
        return Response(InvoiceCompatibilitySerializer(invoice).data)

    @action(detail=True, methods=["post"])
    def recalculate(self, request, pk=None):
        """Recalculate line item totals and payments."""
        invoice = self.get_object()
        invoice.recalculate_from_items()
        invoice.recalculate_payments()
        return Response(InvoiceCompatibilitySerializer(invoice).data)

    @action(detail=True, methods=["post"], url_path="record-payment")
    def record_payment(self, request, pk=None):
        """Record a manual payment against this invoice."""
        invoice = self.get_object()
        amount = Decimal(str(request.data.get("amount", 0)))
        raw_method = str(request.data.get("method", "CASH")).strip().lower()
        method = PAYMENT_METHOD_NORMALIZE.get(raw_method, raw_method.upper())
        reference = request.data.get("reference", "")

        payment = record_payment(
            invoice,
            amount=amount,
            method=method,
            reference=reference,
            user=request.user if request.user.is_authenticated else None,
        )
        return Response(PaymentSerializer(payment).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="record_payment")
    def record_payment_alias(self, request, pk=None):
        """Backward-compatible snake_case alias for record-payment."""
        return self.record_payment(request, pk=pk)

    @action(detail=True, methods=["post"])
    def send_email(self, request, pk=None):
        """
        Send this invoice via email.
        Accepts optional `recipients` list in request body.
        """
        invoice = self.get_object()
        serializer = SendEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        recipients = serializer.validated_data.get("recipients")

        invoice = send_invoice_email(
            invoice,
            user=request.user if request.user.is_authenticated else None,
            test_recipients=recipients,
        )
        return Response({
            "status": "sent",
            "invoice_number": invoice.invoice_number,
            "sent_at": invoice.sent_at,
        })

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Get invoice summary statistics for the current user."""
        queryset = self.filter_queryset(self.get_queryset())
        total_stats = queryset.aggregate(
            generated_invoices=Count('id'),
            total_amount=Sum('total_amount'),
            paid_amount=Sum('paid_amount'),
            remaining_amount=Sum('remaining_amount'),
            unpaid_count=Count('id', filter=Q(status=InvoiceStatus.UNPAID)),
            partially_paid_count=Count('id', filter=Q(status=InvoiceStatus.PARTIALLY_PAID)),
            paid_count=Count('id', filter=Q(status=InvoiceStatus.PAID))
        )

        serializer = InvoiceSummarySerializer(total_stats)
        return Response(serializer.data)


class PaymentViewSet(viewsets.ModelViewSet):
    queryset = Payment.objects.select_related("invoice", "patient")
    serializer_class = PaymentSerializer
    filterset_fields = {
        "invoice_id": ["exact"],
        "is_verified": ["exact"],
        "method": ["exact"],
        "paid_date": ["month", "year", "date", "gte", "lte"],
        "patient": ["exact"],
        "mapping_status": ["exact"],
        "invoice__invoice_number": ["exact", "icontains"],
        "invoice__status": ["exact"],
        "invoice__total_amount": ["exact", "gte", "lte"],
        "invoice__remaining_amount": ["exact", "gte", "lte"],
        "amount": ["exact", "gte", "lte"],
    }
    search_fields = (
        "=invoice__invoice_number", "patient__first_name", "patient__last_name",
        "=patient__phone", "patient__id", "reference", "gateway_order_id", "gateway_payment_id",
    )
    ordering_fields = (
        "id", "reference", "method", "is_verified", "mapping_status",
        ("patient__first_name", "patient"),
        ("patient__phone", "patient_phone_number"),
        ("invoice__invoice_number", "invoice_number"),
        ("invoice__status", "invoice_status"),
        ("invoice__total_amount", "total_amount"),
        ("invoice__remaining_amount", "remaining_amount"),
        "amount", "paid_date", "created_at", "updated_at",
    )
    ordering = ("-created_at",)

    def get_queryset(self):
        queryset = super().get_queryset()
        is_mapped = self.request.query_params.get("is_mapped")
        if is_mapped is not None:
            mapped = is_mapped.lower() in ("true", "1", "yes")
            if mapped:
                queryset = queryset.filter(patient__isnull=False, invoice__isnull=False)
            else:
                queryset = queryset.filter(Q(patient__isnull=True) | Q(invoice__isnull=True))
        return queryset

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Return totals for payments matching the current payment filters."""
        queryset = self.filter_queryset(self.get_queryset())
        summary = queryset.aggregate(
            total_payments=Count("id"),
            total_amount=Sum("amount"),
            verified_payments=Count("id", filter=Q(is_verified=True)),
            unverified_payments=Count("id", filter=Q(is_verified=False)),
            mapped_payments=Count("id", filter=Q(patient__isnull=False, invoice__isnull=False)),
            unmapped_payments=Count(
                "id", filter=Q(patient__isnull=True) | Q(invoice__isnull=True)
            ),
        )
        summary["total_amount"] = summary["total_amount"] or Decimal("0.00")
        return Response(summary)

    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        payment = self.get_object()
        changed = payment.verify()
        return Response({"changed": changed, "is_verified": payment.is_verified})

    @action(detail=True, methods=["post"])
    def unverify(self, request, pk=None):
        payment = self.get_object()
        changed = payment.unverify()
        return Response({"changed": changed, "is_verified": payment.is_verified})
