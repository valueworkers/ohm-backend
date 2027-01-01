"""
apps/billing/views.py
─────────────────────
API views for the billing, quotation, order, and invoice domain.
"""
import calendar
from datetime import date
from collections import Counter
from decimal import Decimal
from django.core.exceptions import ImproperlyConfigured, ValidationError
import requests
from django.db import transaction
from django.http import HttpResponse
from django.db.models import CharField, Count, DateTimeField, IntegerField, Max, Min, Prefetch, Q,F, Sum
from django.db.models.functions import Cast, Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
import django_filters
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import is_customer_only

from .constants import (
    BookingEntity,
    BookingStatus,
    InvoiceLineType,
    InvoiceStatus,
    InvoiceType,
    PaymentMappingStatus,
    PaymentMethod,
    MANUAL_STATUS_TRANSITIONS,
    PAYMENT_METHOD_NORMALIZE
)

from .models import (
    ContactBooking,
    Invoice,
    InvoiceItem,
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
    auto_update_status,
)
from .serializers import (
    DailyPatientResourceImportSerializer,
    InvoiceSummarySerializer,
    InvoiceDropdownSerializer,
    InvoiceSerializer,
    PaymentCreateSerializer,
    PaymentSerializer,
    ContactBookingSerializer,
    LocationSerializer,
    MonthAvailabilityRequestSerializer,
    MonthAvailabilityResponseSerializer,
    PackageSerializer,
    PatientResourceMappingSerializer,
    PatientSerializer,
    PatientDocumentSerializer,
    PaymentSerializer,
    PrimaryOrderCreateSerializer,
    PrimaryOrderSerializer,
    PrimaryOrderUpdateSerializer,
    QuoteSerializer,
    QuoteTaxSettingsSerializer,
    ResourceInvoiceSerializer,
    SendEmailSerializer,
    SendInvoiceWhatsAppSerializer,
    SecondaryOrderSerializer,
    TernaryOrderCreateSerializer,
    TernaryOrderSerializer,
)
from .resource_import import build_daily_patient_resource_template
from .filters import (
    InvoiceFilter,
    PatientFilter,
    PatientResourceMappingFilter,
    PaymentFilter,
    PrimaryOrderFilter,
    ResourceInvoiceFilter,
    SecondaryOrderFilter,
)
from .services import (
    BillingError,
    create_invoice_from_quote,
    delete_patient_resource_mapping,
    get_patient_month_end_resource_invoice,
    issue_invoice,
    month_period_bounds,
    recalculate_quote,
    record_payment,
    respond_to_quote,
    revise_quote,
    send_invoice_email,
    send_invoice_whatsapp,
    send_quote,
    validate_invoice_payment_amount,
    void_invoice,
)
from .utils import DateParser, PaymentMappingService, MonthAvailabilityChecker, SecondaryOrderHelper


# ---------------------------------------------------------------------------
# Customer Ownership Scoping Helpers
# ---------------------------------------------------------------------------

def _customer_patient_q(user):
    return Q(registered_by=user) | Q(
        pk__in=PrimaryOrder.objects.filter(user=user).values("patient_id")
    )


def _customer_booking_q(user):
    return Q(user=user) | Q(patient__registered_by=user)


def _customer_invoice_q(user):
    return (
        Q(user=user)
        | Q(patient__registered_by=user)
        | Q(secondary_order__primary_order__user=user)
        | Q(ternary_order__secondary_order__primary_order__user=user)
    )


def _send_invoice_whatsapp_response(request, invoice):
    serializer = SendInvoiceWhatsAppSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        result = send_invoice_whatsapp(
            invoice,
            phone=serializer.validated_data["phone"],
            media_file=serializer.validated_data.get("file"),
        )
    except ImproperlyConfigured as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except BillingError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except (RuntimeError, requests.RequestException) as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response(result, status=status.HTTP_200_OK)


def _customer_payment_q(user):
    return (
        Q(patient__registered_by=user)
        | Q(invoice__user=user)
        | Q(invoice__patient__registered_by=user)
        | Q(recorded_by=user)
    )


def _assert_customer_owns_patient(user, patient):
    if is_customer_only(user) and patient is not None:
        if not Patient.objects.filter(_customer_patient_q(user), pk=patient.pk).exists():
            raise PermissionDenied("You can only access your own patients.")


def _parse_billing_month_params(request) -> tuple[int, int]:
    """Parse year/month or billing_month (YYYY-MM) from query params or request body."""
    data = request.data if hasattr(request, "data") and isinstance(request.data, dict) else {}
    billing_month = request.query_params.get("billing_month") or data.get("billing_month")
    if billing_month:
        parts = str(billing_month).strip().split("-")
        if len(parts) != 2:
            raise serializers.ValidationError({"billing_month": "Must be in YYYY-MM format."})
        try:
            year, month = int(parts[0]), int(parts[1])
        except ValueError:
            raise serializers.ValidationError({"billing_month": "Must be in YYYY-MM format."})
    else:
        today = timezone.localdate()
        year_raw = request.query_params.get("year") or data.get("year")
        month_raw = request.query_params.get("month") or data.get("month")
        try:
            year = int(year_raw) if year_raw is not None else today.year
            month = int(month_raw) if month_raw is not None else today.month
        except ValueError:
            raise serializers.ValidationError({"detail": "year and month must be valid integers."})

    if not (1900 <= year <= 2100):
        raise serializers.ValidationError({"year": "Year must be between 1900 and 2100."})
    if not (1 <= month <= 12):
        raise serializers.ValidationError({"month": "Month must be between 1 and 12."})
    return year, month


def _build_month_end_resource_invoice_response(request, *, patient_id=None):
    data = request.data if hasattr(request, "data") and isinstance(request.data, dict) else {}
    pid = patient_id or request.query_params.get("patient") or data.get("patient")
    if not pid:
        return Response({"patient": "This parameter is required."}, status=status.HTTP_400_BAD_REQUEST)
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return Response({"patient": "Must be a valid integer ID."}, status=status.HTTP_400_BAD_REQUEST)

    patient = get_object_or_404(Patient, pk=pid, is_deleted=False)
    _assert_customer_owns_patient(request.user, patient)

    year, month = _parse_billing_month_params(request)

    invoice_id_raw = request.query_params.get("invoice_id") or data.get("invoice_id")
    invoice_id = None
    if invoice_id_raw is not None:
        try:
            invoice_id = int(invoice_id_raw)
        except (TypeError, ValueError):
            return Response({"invoice_id": "Must be a valid integer ID."}, status=status.HTTP_400_BAD_REQUEST)

    issue_raw = request.query_params.get("issue") if "issue" in request.query_params else data.get("issue")
    if request.method == "POST":
        issue_now = True if issue_raw is None else str(issue_raw).lower() in ("true", "1", "yes")
    else:
        issue_now = False

    invoice, aggregated_items = get_patient_month_end_resource_invoice(
        patient,
        year,
        month,
        issue_now=issue_now,
        invoice_id=invoice_id,
    )
    if invoice is None:
        return Response(
            {"detail": f"No resource invoice found for patient {patient.pk} in {year:04d}-{month:02d}."},
            status=status.HTTP_404_NOT_FOUND,
        )

    _, _, month_end = month_period_bounds(date(year, month, 1))
    payload = dict(ResourceInvoiceSerializer(invoice).data)
    payload["billing_period"] = {
        "year": year,
        "month": month,
        "period_start": date(year, month, 1).isoformat(),
        "period_end": month_end.isoformat(),
    }
    return Response(payload, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Quotation ViewSets
# ---------------------------------------------------------------------------

class LocationViewSet(viewsets.ModelViewSet):
    """Manage care locations inside the active tenant schema."""

    queryset = Location.objects.select_related("user").all()
    serializer_class = LocationSerializer
    filterset_fields = ("user", "user__first_name", "user__email", "user__mobile_number", "location_type", "locality", "city", "state")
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

    def get_queryset(self):
        queryset = super().get_queryset()
        if is_customer_only(self.request.user):
            return queryset.filter(
                Q(booked_by=self.request.user) | Q(patient__registered_by=self.request.user)
            )
        return queryset

    def perform_create(self, serializer):
        serializer.save(booked_by=self.request.user)


class PackageFilter(django_filters.FilterSet):
    # Filter by the generic target's model name (for example, ``service``).
    content_type_name = django_filters.CharFilter(
        field_name="content_type__model", lookup_expr="iexact"
    )

    class Meta:
        model = Package
        fields = (
            "content_type", "object_id", "package_type", "period",
            "is_active",
        )


class PackageViewSet(viewsets.ModelViewSet):
    """Manage care packages inside the active tenant schema."""

    queryset = Package.objects.select_related("content_type").all()
    serializer_class = PackageSerializer
    filterset_class = PackageFilter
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

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        if is_customer_only(user):
            queryset = queryset.filter(
                Q(patient__registered_by=user)
                | Q(patient_id__in=PrimaryOrder.objects.filter(user=user).values("patient_id"))
                | Q(uploaded_by=user)
            ).distinct()
        return queryset

    def perform_create(self, serializer):
        _assert_customer_owns_patient(self.request.user, serializer.validated_data.get("patient"))
        document = serializer.save(uploaded_by=self.request.user)
        files = self.request.FILES.getlist("files")
        PatientDocumentFile.objects.bulk_create(
            [PatientDocumentFile(document=document, file=file) for file in files]
        )

    def perform_update(self, serializer):
        target_patient = serializer.validated_data.get(
            "patient", getattr(serializer.instance, "patient", None)
        )
        _assert_customer_owns_patient(self.request.user, target_patient)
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
        "booking_locality",
        "emr_count",
        "affiliate",
        "source",
        "referred_by",
        "is_probono",
    ]
    ordering = ["first_name", "last_name"]

    def get_queryset(self):
        queryset = Patient.objects.all()
        if is_customer_only(self.request.user):
            queryset = queryset.filter(_customer_patient_q(self.request.user))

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

    def perform_update(self, serializer):
        if is_customer_only(self.request.user):
            registered_by = serializer.validated_data.get("registered_by")
            if "registered_by" in serializer.validated_data and registered_by != self.request.user:
                raise PermissionDenied("You cannot reassign patient ownership.")
        serializer.save()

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

    search_fields = (
        "patient__id", "patient__patient_id", "=patient__phone", "=patient__email",
        "patient__first_name", "patient__last_name",
        "secondary_orders__venue__name", "secondary_orders__venue__location__locality",
        "secondary_orders__venue__location__city",
    )
    filterset_class = PrimaryOrderFilter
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

    def get_permission_model(self):
        if self.action in ("add_ternary_service", "update_ternary_service"):
            return TernaryOrder
        return PrimaryOrder

    def _base_queryset(self):
        return PrimaryOrder.objects.select_related("patient", "user").annotate(
            venue=Min("secondary_orders__venue__name"),
            service=Min("secondary_orders__service__name"),
            package=Min("secondary_orders__package__name"),
            client_address=Min(Cast("secondary_orders__client_address", CharField())),
        ).prefetch_related(
            Prefetch("secondary_orders", queryset=SecondaryOrder.objects.select_related(
                "package", "venue", "venue__location", "service"
            ).prefetch_related(
                "ternary_orders__package",
                "ternary_orders__service",
                "ternary_orders__venue",
                "ternary_orders__venue__location",
            ))
        )

    def get_queryset(self):
        qs = self._base_queryset()
        if is_customer_only(self.request.user):
            qs = qs.filter(_customer_booking_q(self.request.user))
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
        _assert_customer_owns_patient(request.user, data.get("patient"))
        if is_customer_only(request.user):
            data["discount_amount"] = Decimal("0.00")
            data["premium_amount"] = Decimal("0.00")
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
        order = PrimaryOrder.objects.create(user=request.user, **data)
        patient = order.patient
        has_active_registration_fee = SecondaryOrder.objects.filter(
            primary_order__patient=patient,
            is_registration_fee=True,
        ).exclude(
            Q(status=BookingStatus.CANCELLED) | Q(primary_order__status=BookingStatus.CANCELLED)
        ).exists()
        if not patient.is_registration_fees_paid and not has_active_registration_fee and package.registration_fees > 0:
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
        order.refresh_from_secondaries()
        order = self._base_queryset().get(pk=order.pk)
        return Response(PrimaryOrderSerializer(order, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        order = self.get_object()
        serializer = PrimaryOrderUpdateSerializer(order, data=request.data, partial=kwargs.pop("partial", False), context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        if is_customer_only(request.user):
            _assert_customer_owns_patient(request.user, data.get("patient", order.patient))
            data.pop("discount_amount", None)
            data.pop("premium_amount", None)
        needs_secondary_sync = bool(
            data.keys()
            & {
                "package",
                "venue",
                "service",
                "client_address",
                "start_datetime",
                "end_datetime",
                "raw_dates",
                "discount_amount",
                "premium_amount",
            }
        )
        package = data.pop("package", None)
        venue = data.pop("venue", None)
        service = data.pop("service", None)
        client_address = data.pop("client_address", None)
        raw_dates = data.get("raw_dates", order.raw_dates)
        latest = order.secondary_orders.filter(is_registration_fee=False).select_related("package", "venue", "service").order_by("-end_datetime").first()
        package = package or (latest.package if latest else None)
        if needs_secondary_sync and package and raw_dates:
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
        if needs_secondary_sync and package:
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
        order.refresh_from_secondaries()
        order = self._base_queryset().get(pk=order.pk)
        if needs_secondary_sync:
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
        if is_customer_only(request.user):
            raise PermissionDenied("You do not have permission to change booking status.")
        order = self.get_object()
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
    filterset_class = SecondaryOrderFilter
    search_fields = (
        "order_id", "primary_order__order_id", "primary_order__patient__first_name",
        "primary_order__patient__last_name", "primary_order__patient__patient_id",
        "service__name", "package__name",
        "venue__name", "venue__location__locality",
    )
    ordering_fields = ("start_datetime", "end_datetime", "status", "subtotal", "created_at")

    def get_queryset(self):
        qs = SecondaryOrder.objects.select_related(
            "primary_order__patient", "primary_order__user",
            "package", "venue", "venue__location", "service",
        ).prefetch_related(
            "ternary_orders__package",
            "ternary_orders__venue",
            "ternary_orders__venue__location",
            "ternary_orders__service",
        )
        if is_customer_only(self.request.user):
            qs = qs.filter(
                Q(primary_order__user=self.request.user)
                | Q(primary_order__patient__registered_by=self.request.user)
            )
        params = self.request.query_params
        if self.action == "list" and not params.get("is_registration_fee"):
            qs = qs.filter(is_registration_fee=False)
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
    permission_model = Patient

    def get(self, request, *args, **kwargs):
        return self._handle(request.query_params)

    def post(self, request, *args, **kwargs):
        return self._handle(request.data)

    def _handle(self, data):
        serializer = MonthAvailabilityRequestSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        patient_qs = Patient.objects.all()
        if is_customer_only(self.request.user):
            patient_qs = patient_qs.filter(_customer_patient_q(self.request.user))
        get_object_or_404(patient_qs, pk=values["patient_id"])
        result = MonthAvailabilityChecker(
            patient_id=values["patient_id"], month=values["month"], year=values["year"],
            exclude_order_id=values.get("exclude_order_id"),
        ).check()
        return Response(MonthAvailabilityResponseSerializer(result).data)


class LobbyOrderViewSet(PrimaryOrderViewSet):
    """Bookings with periods awaiting approval or on hold."""

    def get_permission_model(self):
        if self.action == "bulk_action":
            return SecondaryOrder
        return super().get_permission_model()

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(
                secondary_orders__is_registration_fee=False,
                secondary_orders__status__in=(BookingStatus.LOBBY, BookingStatus.HOLD),
            )
            .distinct()
        )

    @action(detail=True, methods=("post",), url_path="bulk-action")
    @transaction.atomic
    def bulk_action(self, request, pk=None):
        order = self.get_object()
        ids = request.data.get("ids", [])
        action_name = request.data.get("action")
        valid_actions = ("APPROVE", "REJECT", "HOLD")
        if action_name not in valid_actions or not isinstance(ids, list) or not ids:
            return Response({"detail": "Provide ids and a valid action (APPROVE, REJECT, HOLD)."}, status=status.HTTP_400_BAD_REQUEST)
        rows = list(order.secondary_orders.filter(pk__in=ids).exclude(is_registration_fee=True))
        if not rows:
            return Response({"detail": "No matching secondary orders found."}, status=status.HTTP_404_NOT_FOUND)

        now = timezone.now()
        if action_name == "APPROVE":
            matched_ids = []
            for row in rows:
                new_status = auto_update_status(row.start_datetime, row.end_datetime)
                self._assert_status_transition(row.status, new_status)
                row.status = new_status
                row.status_locked = False
                row.updated_at = now
                matched_ids.append(row.pk)
            SecondaryOrder.objects.bulk_update(rows, ["status", "status_locked", "updated_at"])

            ternaries = list(
                TernaryOrder.objects.filter(secondary_order_id__in=matched_ids)
                .exclude(status=BookingStatus.CANCELLED)
            )
            ternaries_to_update = []
            for ternary in ternaries:
                if ternary.status in (BookingStatus.LOBBY, BookingStatus.HOLD) or not ternary.status_locked:
                    ternary.status = auto_update_status(ternary.start_datetime, ternary.end_datetime)
                    ternary.status_locked = False
                    ternary.updated_at = now
                    ternaries_to_update.append(ternary)
            if ternaries_to_update:
                TernaryOrder.objects.bulk_update(ternaries_to_update, ["status", "status_locked", "updated_at"])
        else:
            target_status = BookingStatus.CANCELLED if action_name == "REJECT" else BookingStatus.HOLD
            for row in rows:
                self._assert_status_transition(row.status, target_status)
            matched_ids = [row.pk for row in rows]
            SecondaryOrder.objects.filter(pk__in=matched_ids).update(
                status=target_status,
                status_locked=True,
                updated_at=now,
            )
            for row_id in matched_ids:
                SecondaryOrderHelper.cascade_status_change(
                    order,
                    target_status,
                    specific_secondary_id=row_id,
                )

        order.refresh_from_secondaries()
        self._sync_booking_invoices(order)
        order = self._base_queryset().get(pk=order.pk)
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
    """
    ViewSet for managing invoices.
        
    Handles:
    - Manual invoice creation for specific periods
    - Retrieving invoice details and payments
    - Manual recalculation endpoints
    """
  
    queryset = Invoice.objects.select_related(
        'secondary_order__primary_order__patient',
        'secondary_order__primary_order__user',
        'secondary_order__venue__location',
        'secondary_order__service',
        'secondary_order__package',
        'ternary_order__secondary_order__primary_order__patient',
        'ternary_order__secondary_order__primary_order__user',
        'ternary_order__secondary_order__venue__location',
        'ternary_order__secondary_order__service',
        'ternary_order__secondary_order__package',
        'ternary_order__venue__location',
        'ternary_order__service',
        'ternary_order__package',
        'venue__location',
        'service',
        'user',
        'patient',
    ).prefetch_related('payments')

    serializer_class = InvoiceSerializer
    search_fields = [
        'invoice_number',
        'patient__id',
        '=patient__patient_id',
        '=patient__phone',
        '=patient__email',
        'patient__first_name',
        'patient__last_name',
        'user__first_name',
        'user__last_name',
        'secondary_order__venue__location__locality',
        'ternary_order__venue__location__locality',
        'venue__location__locality',
        'status'
    ]
    
    filterset_class = InvoiceFilter

    ordering_fields = [
        'user', 'patient','patient__first_name','patient__last_name',
        'created_at', 'period_start', 'period_end',
        'issue_date', 'status', 'total_amount',
        'secondary_order__venue__location__locality',
        'secondary_order__booking_type',
    ]
    ordering = ['-created_at']
    
      # ── Constants ──────────────────────────────────────────────────────────────

    FY_START_MONTH = 4

    # ── FY helpers ─────────────────────────────────────────────────────────────

    def _get_fy_range(self, fy_year):
        """
        FY2025 = Apr 2024 → Mar 2025
        Returns (start_year, start_month, end_year, end_month)
        """
        return (fy_year - 1, self.FY_START_MONTH, fy_year, self.FY_START_MONTH - 1)

    def _current_fy(self):
        today = date.today()
        return today.year if today.month < self.FY_START_MONTH else today.year + 1

    def _cy_to_fy(self, cy_year, cy_month):
        return cy_year + 1 if cy_month >= self.FY_START_MONTH else cy_year

    # ── Filter parsers ─────────────────────────────────────────────────────────

    def _parse_filters(self, request):
        """
        Parse year / month / year_type from query params.
        month=0 → all months.
        """
        year_param      = request.query_params.get("year")
        month_param     = request.query_params.get("month")
        year_type_param = request.query_params.get("year_type", "CY").upper()

        if year_type_param not in ("CY", "FY"):
            raise ValidationError("year_type must be 'CY' or 'FY'.")

        if not year_param:
            year = self._current_fy() if year_type_param == "FY" else date.today().year
        else:
            try:
                year = int(year_param)
            except ValueError:
                raise ValidationError("Year must be a valid integer.")

        if month_param:
            try:
                month = int(month_param)
            except ValueError:
                raise ValidationError("Month must be a valid integer between 1 and 12.")
            if not 1 <= month <= 12:
                raise ValidationError("Month must be between 1 and 12.")
        else:
            month = 0

        return year, month, year_type_param

    def _apply_period_filter(self, queryset):
        params = self.request.query_params

        # No period filter passed: return the queryset unchanged
        if not any(params.get(key) for key in ("year", "month", "year_type")):
            return queryset

        year, month, year_type = self._parse_filters(self.request)

        if year_type == "FY":
            start_year, start_month, end_year, end_month = self._get_fy_range(year)
            if month == 0:
                queryset = queryset.filter(
                    period_end__gte=date(start_year, start_month, 1),
                    period_end__lte=date(end_year, end_month, calendar.monthrange(end_year, end_month)[1])
                )
            else:
                cy_year = start_year if month >= self.FY_START_MONTH else end_year
                queryset = queryset.filter(
                    period_end__year=cy_year,
                    period_end__month=month
                )
        else:
            # CY
            if month == 0:
                queryset = queryset.filter(period_end__year=year)
            else:
                queryset = queryset.filter(
                    period_end__year=year,
                    period_end__month=month
                )

        return queryset


    def get_permission_model(self):
        if self.action in ("add_payment", "initiate_razorpay", "verify_razorpay"):
            return Payment
        return Invoice

    def get_queryset(self):
        queryset = super().get_queryset().exclude(invoice_type_tag=InvoiceType.RESOURCE)
        if is_customer_only(self.request.user):
            queryset = queryset.filter(_customer_invoice_q(self.request.user))
        return self._apply_period_filter(queryset)

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())

        allowed_ordering = {
            'registration_date', '-registration_date',
            'total_invoice_amount', '-total_invoice_amount',
            'total_paid', '-total_paid',
            'total_balance', '-total_balance',
            'patient_first_name', '-patient_first_name',
            'patient_last_name', '-patient_last_name',
        }
        ordering_param = request.query_params.get('ordering')

        groups = (
            queryset
            .values('user_id', 'patient_id')
            .annotate(
                total_invoice_amount=Sum('total_amount'),
                total_paid=Sum('paid_amount'),
                total_balance=Sum('remaining_amount'),
                patient_first_name=F('patient__first_name'),
                patient_last_name=F('patient__last_name'),   
                registration_date=F('patient__registration_date'),
            )
        )
        if ordering_param in allowed_ordering:
            groups = groups.order_by(ordering_param)
        else:
            groups = groups.order_by('user_id', 'patient_id')

        page = self.paginate_queryset(list(groups))
        active_groups = page if page is not None else list(groups)

        if not active_groups:
            grouped_data = []
        else:
            pair_filter = Q()
            for g in active_groups:
                pair_filter |= Q(user_id=g['user_id'], patient_id=g['patient_id'])

            invoices = (
                queryset
                .filter(pair_filter)
                .select_related('user', 'patient')
                .order_by('user_id', 'patient_id')
            )

            invoices_by_pair = {}
            for inv in invoices:
                invoices_by_pair.setdefault((inv.user_id, inv.patient_id), []).append(inv)

            grouped_data = []
            for g in active_groups:
                pair = (g['user_id'], g['patient_id'])
                invoices_list = invoices_by_pair.get(pair, [])
                if not invoices_list:
                    continue
                first_invoice = invoices_list[0]
                user = first_invoice.user
                patient = first_invoice.patient

                grouped_data.append({
                    "user_id": user.id if user else None,
                    "user_name": user.get_full_name() if user else None,
                    "patient_id": patient.id if patient else None,
                    "patient_name": patient.get_full_name() if patient else None,
                    "patient_registration_date": patient.registration_date if patient else None,
                    "patient_phone": patient.phone if patient else None,
                    "total_invoice_amount": str(g['total_invoice_amount']),
                    "total_paid": str(g['total_paid']),
                    "total_balance": str(g['total_balance']),
                    "invoices": self.serializer_class(invoices_list, many=True).data
                })

        if page is not None:
            return self.get_paginated_response(grouped_data)
        return Response(grouped_data)

 
    @action(detail=True, methods=['get'])
    def recalculate(self, request, pk=None):
        """
        Manually recalculate invoice totals based on current bookings and payments.
        """
        invoice = self.get_object()
        invoice.recalculate_totals()
        invoice.recalculate_payments()

        serializer = InvoiceSerializer(invoice)
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'], url_path='send-whatsapp')
    def send_whatsapp(self, request, pk=None):
        """Send this invoice PDF to a phone number via Fast2SMS WhatsApp."""
        invoice = self.get_object()
        return _send_invoice_whatsapp_response(request, invoice)

    @action(detail=True, methods=['post'])
    def add_payment(self, request, pk=None):
        """
        Add a payment to an invoice.
        When method='WALLET', balance is debited from the customer's wallet atomically.
        """
        from django.db import transaction as db_transaction
        from wallet.models import Wallet

        invoice = self.get_object()

        serializer = PaymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        method = data.get('method')
        customer_only = is_customer_only(request.user)

        with db_transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
            try:
                validate_invoice_payment_amount(
                    invoice,
                    data['amount'],
                    reference=data.get('reference', ''),
                )
            except BillingError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            if method == PaymentMethod.WALLET:
                wallet_user = request.user if customer_only else invoice.user
                wallet = Wallet.objects.select_for_update().get_or_create(user=wallet_user)[0]
                amount = data['amount']
                if not wallet.can_debit(amount):
                    return Response(
                        {'error': f'Insufficient wallet balance. Available: {wallet.balance}, Required: {amount}'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                txn = wallet.debit(
                    amount=amount,
                    source_type='ORDER_PAYMENT',
                    reference_id=str(invoice.id),
                    description=f'Payment for invoice {invoice.invoice_number}',
                )
                data = {
                    **data,
                    'reference': txn.transaction_id,
                    'is_verified': True,
                    'mapping_status':PaymentMappingStatus.AUTO_MAPPED
                }
            elif customer_only:
                data['is_verified'] = False

            payment = Payment.objects.create(
                invoice=invoice,
                patient=invoice.patient,
                recorded_by=request.user,
                **data
            )
            invoice.recalculate_payments()

        payment_serializer = PaymentSerializer(payment)
        return Response(payment_serializer.data, status=status.HTTP_201_CREATED)
    
    @action(detail=True, methods=['post'])
    def initiate_razorpay(self, request, pk=None):
        """
        Create a Razorpay order for a specific invoice.
        Returns order details needed to open the checkout popup.
        """
        invoice = self.get_object()

        # Don't allow payment on already-paid invoices
        if invoice.status == InvoiceStatus.PAID:
            return Response(
                {'error': 'Invoice is already fully paid.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Use remaining_amount so partial payments work correctly
        amount_paise = int(invoice.remaining_amount * 100)

        if amount_paise <= 0:
            return Response(
                {'error': 'No outstanding balance on this invoice.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        order = RAZORPAY_CLIENT.order.create({
            'amount':          amount_paise,
            'currency':        'INR',
            'payment_capture': 1,
            'notes': {
                'invoice_number': invoice.invoice_number,
                'invoice_id':     str(invoice.id),
                'patient':        invoice.patient.get_full_name() if invoice.patient else '',
            }
        })

        return Response({
            'order_id':       order['id'],
            'amount':         amount_paise,
            'currency':       'INR',
            'key_id':         settings.RAZORPAY_KEY_ID,
            'invoice_number': invoice.invoice_number,
            'patient_name':   invoice.patient.get_full_name() if invoice.patient else '',
        })

    @action(detail=True, methods=['post'])
    def verify_razorpay(self, request, pk=None):
        """
        Verify Razorpay signature and record the payment on the invoice.
        On success, creates a verified Payment and recalculates the invoice.
        """
        invoice = self.get_object()

        razorpay_order_id   = request.data.get('razorpay_order_id')
        razorpay_payment_id = request.data.get('razorpay_payment_id')
        razorpay_signature  = request.data.get('razorpay_signature')

        if not all([razorpay_order_id, razorpay_payment_id, razorpay_signature]):
            return Response(
                {'error': 'razorpay_order_id, razorpay_payment_id and razorpay_signature are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # HMAC-SHA256 signature verification — never skip this
        msg      = f"{razorpay_order_id}|{razorpay_payment_id}".encode()
        expected = hmac.new(
            settings.RAZORPAY_KEY_SECRET.encode(),
            msg, hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(expected, razorpay_signature):
            return Response(
                {'error': 'Payment verification failed. Invalid signature.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Fetch actual amount charged from Razorpay (source of truth)
        rz_payment = RAZORPAY_CLIENT.payment.fetch(razorpay_payment_id)
        amount_paid = Decimal(rz_payment['amount']) / 100  # paise → rupees

        with transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
            existing_payment = Payment.objects.filter(
                method=PaymentMethod.RAZORPAY,
                reference=razorpay_payment_id,
            ).first()
            if existing_payment:
                if existing_payment.invoice_id == invoice.pk and existing_payment.amount == amount_paid:
                    return Response(PaymentSerializer(existing_payment).data, status=status.HTTP_200_OK)
                return Response(
                    {'error': 'Razorpay payment ID was already recorded with different payment details.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                validate_invoice_payment_amount(invoice, amount_paid)
            except BillingError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            payment = Payment.objects.create(
                invoice     = invoice,
                patient     = invoice.patient,
                amount      = amount_paid,
                method      = PaymentMethod.RAZORPAY,
                reference   = razorpay_payment_id,  # overrides the auto-generated PAY-xxx
                is_verified = True,                 # signature verified above
            )
            invoice.recalculate_payments()

        serializer = PaymentSerializer(payment)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @staticmethod
    def _aggregate_summary(queryset, *, coalesce_amounts: bool = False) -> dict:
        """Aggregate invoice totals and per-status counts for summary endpoints."""
        amount_agg = (
            (lambda field: Coalesce(Sum(field), Decimal("0.00")))
            if coalesce_amounts
            else Sum
        )
        return queryset.aggregate(
            generated_invoices=Count("id"),
            total_amount=amount_agg("total_amount"),
            paid_amount=amount_agg("paid_amount"),
            remaining_amount=amount_agg("remaining_amount"),
            unpaid_count=Count("id", filter=Q(status= InvoiceStatus.UNPAID)),
            issued_count=Count("id", filter=Q(status=InvoiceStatus.ISSUED)),
            partially_paid_count=Count("id", filter=Q(status=InvoiceStatus.PARTIALLY_PAID)),
            paid_count=Count("id", filter=Q(status=InvoiceStatus.PAID)),
            overdue_count=Count("id", filter=Q(status=InvoiceStatus.OVERDUE)),
        )

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Get invoice summary statistics for the current user."""
        queryset = self.filter_queryset(self.get_queryset())
        total_stats = self._aggregate_summary(queryset)
        serializer = InvoiceSummarySerializer(total_stats)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def overdue(self, request):
        """Get all overdue invoices (due_date passed and status not PAID)."""
        today = timezone.now().date()
        overdue_invoices = self.get_queryset().filter(
            due_date__lt=today,
            status__in=['UNPAID', 'PARTIALLY_PAID']
        )
        
        serializer = self.serializer_class(overdue_invoices, many=True)
        return Response(serializer.data)
        
    @action(detail=False, methods=['get'])
    def dropdown(self, request):
        """
        Returns a lightweight list of invoices for use in dropdown/select inputs.
        Supports ?patient=, ?status=, ?search= for filtering.
        """
        queryset = self.get_queryset().order_by('-created_at').exclude(status=InvoiceStatus.PAID)

        queryset = self.filter_queryset(queryset)

        serializer = InvoiceDropdownSerializer(queryset, many=True)
        return Response(serializer.data)


class ResourceInvoiceViewSet(viewsets.ModelViewSet):
    """Dedicated read/manage API for resource-based invoices, isolated from booking invoices."""

    permission_model = Invoice
    serializer_class = ResourceInvoiceSerializer
    filterset_class = ResourceInvoiceFilter
    http_method_names = ["get", "post", "head", "options"]
    search_fields = [
        "invoice_number",
        "patient__id",
        "=patient__patient_id",
        "=patient__phone",
        "=patient__email",
        "patient__first_name",
        "patient__last_name",
        "status",
    ]
    ordering_fields = ["id", "issue_date", "due_date", "period_start", "period_end", "total_amount", "created_at"]
    ordering = ["-issue_date", "-created_at"]

    def get_permission_model(self):
        if self.action == "add_payment":
            return Payment
        return Invoice

    def get_queryset(self):
        qs = (
            Invoice.objects.select_related("patient", "user")
            .prefetch_related("items__resource", "items__resource_variant", "payments")
            .filter(
                invoice_type_tag=InvoiceType.RESOURCE,
                booking_entity=BookingEntity.RESOURCE,
                secondary_order__isnull=True,
                ternary_order__isnull=True,
            )
        )
        if is_customer_only(self.request.user):
            qs = qs.filter(_customer_invoice_q(self.request.user))
        return qs

    def create(self, request, *args, **kwargs):
        return Response(
            {"detail": "Use /api/billing/patient-resources/ to create resource mappings and invoices."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @action(detail=False, methods=["get", "post"], url_path="month-end")
    def month_end(self, request):
        """Retrieve (GET) or finalize/issue (POST) the month-end aggregate resource invoice for a patient."""
        return _build_month_end_resource_invoice_response(request)

    @action(detail=True, methods=["post"], url_path="send-whatsapp")
    def send_whatsapp(self, request, pk=None):
        """Send this resource invoice PDF to a phone number via Fast2SMS WhatsApp."""
        invoice = self.get_object()
        return _send_invoice_whatsapp_response(request, invoice)

    @action(detail=True, methods=["post"])
    def issue(self, request, pk=None):
        """Finalize and issue a draft resource invoice."""
        invoice = self.get_object()
        try:
            invoice = issue_invoice(invoice)
        except BillingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(invoice).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        """Void a resource invoice."""
        invoice = self.get_object()
        try:
            invoice = void_invoice(invoice)
        except BillingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(invoice).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def add_payment(self, request, pk=None):
        """Record a payment against a resource invoice."""
        invoice = self.get_object()
        serializer = PaymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        try:
            payment = record_payment(
                invoice,
                amount=data["amount"],
                method=data["method"],
                reference=data.get("reference", ""),
                paid_at=data.get("paid_date"),
                user=request.user,
                is_verified=not is_customer_only(request.user),
            )
        except BillingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PaymentSerializer(payment).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Aggregate summary statistics for resource-based invoices only."""
        queryset = self.filter_queryset(self.get_queryset())
        stats = InvoiceViewSet._aggregate_summary(queryset, coalesce_amounts=True)
        return Response(InvoiceSummarySerializer(stats).data)


class PatientResourceMappingViewSet(viewsets.ModelViewSet):
    """CRUD API for mapping resources/variants to patients by date using Invoice and InvoiceItem."""

    permission_model = InvoiceItem
    serializer_class = PatientResourceMappingSerializer
    filterset_class = PatientResourceMappingFilter
    search_fields = [
        "description",
        "specification",
        "resource__name",
        "resource__brand",
        "invoice__invoice_number",
        "invoice__patient__first_name",
        "invoice__patient__last_name",
    ]
    ordering_fields = ["id", "date", "quantity", "unit_price", "amount", "position"]
    ordering = ["-date", "-id"]

    def get_permission_model(self):
        if self.action == "month_end_invoice":
            return Invoice
        return InvoiceItem

    def get_queryset(self):
        qs = (
            InvoiceItem.objects.select_related(
                "invoice",
                "invoice__patient",
                "resource",
                "resource_variant",
            )
            .filter(
                line_type=InvoiceLineType.RESOURCE,
                invoice__invoice_type_tag=InvoiceType.RESOURCE,
                invoice__booking_entity=BookingEntity.RESOURCE,
                invoice__secondary_order__isnull=True,
                invoice__ternary_order__isnull=True,
                invoice__patient__isnull=False,
            )
            .exclude(invoice__status__in=[InvoiceStatus.VOID, InvoiceStatus.CANCELLED])
        )
        if is_customer_only(self.request.user):
            qs = qs.filter(
                Q(invoice__user=self.request.user)
                | Q(invoice__patient__registered_by=self.request.user)
            )
        return qs

    def perform_destroy(self, instance):
        try:
            delete_patient_resource_mapping(instance)
        except BillingError as exc:
            raise serializers.ValidationError({"detail": str(exc)})

    @action(detail=False, methods=["get"], url_path="bulk-import-template")
    def bulk_import_template(self, request):
        response = HttpResponse(
            build_daily_patient_resource_template(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = 'attachment; filename="daily_patient_resource_template.xlsx"'
        return response

    @action(detail=False, methods=["post"], url_path="bulk-import")
    def bulk_import(self, request):
        """Create daily resource mappings in a single transaction."""
        if not isinstance(request.data, list) or not request.data:
            return Response(
                {"detail": "Payload must be a non-empty list."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = DailyPatientResourceImportSerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            items = serializer.save()
        return Response(
            {"created_count": len(items), "results": PatientResourceMappingSerializer(items, many=True).data},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=["get", "post"], url_path="month-end-invoice")
    def month_end_invoice(self, request):
        """Retrieve (GET) or finalize/issue (POST) the month-end aggregate resource invoice for a patient."""
        return _build_month_end_resource_invoice_response(request)

class PaymentViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing payments.
        
    Handles:
    - Recording payments
    - Verifying/unverifying payments
    - Tracking payment methods
    """
    search_fields = [
        "=invoice__invoice_number",
        "patient__first_name",
        "patient__last_name",
        "=patient__phone",
        "patient__id",
        "invoice__secondary_order__venue__location__locality",
        "invoice__ternary_order__venue__location__locality",
        "invoice__venue__location__locality",
    ]

    filterset_class = PaymentFilter
    
    ordering_fields = [
        'id',
        'reference',
        'method',
        'is_verified',
        'mapping_status',
        ('patient__first_name', 'patient'),
        ('patient__phone', 'patient_phone_number'),
        ('invoice__invoice_number', 'invoice_number'),
        ('invoice__status', 'invoice_status'),
        ('invoice__total_amount', 'total_amount'),
        ('invoice__remaining_amount', 'remaining_amount'),
        'amount',
        'paid_date',
        'created_at',
        'updated_at',
    ]
    ordering = ['-created_at']
    
    def get_queryset(self):
        """Get payments"""
        queryset = Payment.objects.select_related(
            'invoice',
            'invoice__venue__location',
            'invoice__service',
            'invoice__secondary_order__primary_order',
            'invoice__secondary_order__venue__location',
            'invoice__ternary_order__venue__location',
            'patient',
        )
        if is_customer_only(self.request.user):
            queryset = queryset.filter(_customer_payment_q(self.request.user))

        is_mapped = self.request.query_params.get("is_mapped")

        if is_mapped is not None:
            is_mapped = is_mapped.lower() == "true"

            if is_mapped:
                queryset = queryset.filter(
                    patient__isnull=False,
                    invoice__isnull=False,
                )
            else:
                queryset = queryset.filter(
                    Q(patient__isnull=True) |
                    Q(invoice__isnull=True)
                )

        return queryset
    
    def get_serializer_class(self):
        """Return appropriate serializer based on action"""
        if self.action == 'create':
            return PaymentCreateSerializer
        return PaymentSerializer
    
    @transaction.atomic
    def create(self, request, *args, **kwargs):
        """
        Create a new payment.
        Invoice status is automatically recalculated.
        """
        invoice_id = request.data.get('invoice_id')
        invoice_qs = Invoice.objects.select_for_update()
        if is_customer_only(request.user):
            invoice_qs = invoice_qs.filter(_customer_invoice_q(request.user))

        try:
            invoice = invoice_qs.get(id=invoice_id)
        except Invoice.DoesNotExist:
            return Response(
                {'error': 'Invoice not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = PaymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = dict(serializer.validated_data)
        try:
            validate_invoice_payment_amount(
                invoice,
                validated['amount'],
                reference=validated.get('reference', ''),
            )
        except BillingError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if is_customer_only(request.user):
            validated['is_verified'] = False

        payment = Payment.objects.create(
            invoice=invoice,
            patient=invoice.patient,
            recorded_by=request.user,
            **validated
        )
                
        output_serializer = PaymentSerializer(payment)
        return Response(output_serializer.data, status=status.HTTP_201_CREATED)
    
    @transaction.atomic
    @action(detail=False, methods=['post'], url_path='create-unmapped')
    def create_unmapped_payment(self, request, *args, **kwargs):
        """
        Create an unmapped payment entry.
        Invoice and patient are optional.
        """
        if is_customer_only(request.user):
            raise PermissionDenied("Customers cannot create unmapped payments.")

        serializer = PaymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        invoice = None
        patient = None

        invoice_id = request.data.get('invoice_id')
        patient_id = request.data.get('patient_id')

        # Optional invoice lookup
        if invoice_id:
            try:
                invoice = Invoice.objects.get(id=invoice_id)
                patient = invoice.patient
            except Invoice.DoesNotExist:
                return Response(
                    {'error': 'Invoice not found'},
                    status=status.HTTP_404_NOT_FOUND
                )

        # Optional patient lookup if invoice is not provided
        elif patient_id:
            try:
                patient = Patient.objects.get(id=patient_id)
            except Patient.DoesNotExist:
                return Response(
                    {'error': 'Patient not found'},
                    status=status.HTTP_404_NOT_FOUND
                )

        payment = Payment.objects.create(
            invoice=invoice,
            patient=patient,
            recorded_by=request.user,
            **serializer.validated_data
        )

        output_serializer = PaymentSerializer(payment)

        return Response(
            output_serializer.data,
            status=status.HTTP_201_CREATED
        )
    
    @action(detail=False, methods=['get'], url_path='unmapped-payments')
    def unmapped_payments(self, request):
        """Get all verified payments."""
        queryset = self.get_queryset().filter(
            Q(invoice__isnull=True) | Q(patient__isnull=True)
        )
        queryset = self.filter_queryset(queryset)

        page = self.paginate_queryset(queryset)
        serializer = self.get_serializer(page, many=True)
        return self.get_paginated_response(serializer.data)

    @action(detail=False, methods=['post'], url_path='upfront-payment')
    @transaction.atomic
    def upfront_payment(self, request):
        """
        Accept one lump-sum payment for an entire PrimaryOrder.
        Creates invoices (if not exist) for each SecondaryOrder,
        then splits and maps the payment across them.

        Payload:
        {
            "primary_order_id": 12,
            "amount": "30000",
            "method": "CASH",
            "reference": "REC-2026-001",
            "paid_date": "2026-06-05"
        }
        """
        primary_order_id = request.data.get('primary_order_id')

        if not primary_order_id:
            return Response(
                {'error': 'primary_order_id is required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ── Validate payment fields via existing serializer ────────────────────
        serializer = PaymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = dict(serializer.validated_data)
        if is_customer_only(request.user):
            validated['is_verified'] = False

        amount = validated['amount']
        
        # ── Fetch PrimaryOrder ─────────────────────────────────────────────────
        order_qs = PrimaryOrder.objects.select_for_update().prefetch_related('secondary_orders')
        if is_customer_only(request.user):
            order_qs = order_qs.filter(_customer_booking_q(request.user))
        try:
            primary_order = order_qs.get(id=primary_order_id)
        except PrimaryOrder.DoesNotExist:
            return Response({'error': 'PrimaryOrder not found.'}, status=status.HTTP_404_NOT_FOUND)

        secondary_orders = primary_order.secondary_orders.exclude(
            status=BookingStatus.CANCELLED
        )

        if not secondary_orders.exists():
            return Response(
                {'error': 'No active secondary orders found for this order.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ── Get or create invoices per SecondaryOrder ──────────────────────────
        invoices = []
        for secondary in secondary_orders:
            subtotal = secondary.subtotal or Decimal("0.00")
            invoice, created = Invoice.objects.get_or_create(
                secondary_order=secondary,
                period_start=secondary.start_datetime,
                period_end=secondary.end_datetime,
                defaults={
                    "patient":          primary_order.patient,
                    "user":             primary_order.user,
                    "subtotal":         subtotal,
                    "total_amount":     subtotal,
                    "remaining_amount": subtotal,
                    "status":           InvoiceStatus.UNPAID,
                    "booking_entity":   getattr(secondary, "booking_entity", getattr(primary_order, "booking_entity", BookingEntity.VENUE)),
                    "venue":            secondary.venue,
                    "service":          secondary.service,
                },
            )

            if not created:
                invoice.subtotal         = subtotal
                invoice.total_amount     = invoice._compute_non_itemized_total()
                invoice.remaining_amount = invoice.balance_due
                invoice.save(
                    update_fields=["subtotal", "total_amount", "remaining_amount"]
                )
                
            if invoice.status != InvoiceStatus.PAID:
                invoices.append(invoice)

        if not invoices:
            return Response(
                {'error': 'All invoices for this order are already fully paid.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ── Validate amount doesn't exceed total remaining ─────────────────────
        total_remaining = sum(inv.remaining_amount for inv in invoices)

        if amount > total_remaining:
            transaction.set_rollback(True)
            return Response(
                {
                    'error': f'Payment amount {amount} exceeds total outstanding balance {total_remaining}.',
                    'total_remaining': str(total_remaining),
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ── Split and map payment across invoices ──────────────────────────────
        remaining_pot = amount
        created_payments = []

        for invoice in invoices:
            if remaining_pot <= 0:
                break
            if invoice.remaining_amount <= 0:
                continue

            amount_for_this = min(invoice.remaining_amount, remaining_pot)
            remaining_pot -= amount_for_this

            payment = Payment.objects.create(
                invoice=invoice,
                patient=invoice.patient,
                mapping_status=PaymentMappingStatus.MANUAL,
                recorded_by=request.user,
                **{**validated, 'amount': amount_for_this}  # override amount per invoice
            )
            invoice.recalculate_payments()
            created_payments.append(payment)

        # Keep the parent booking's status aligned with its service periods
        # after the upfront-payment invoice split has completed.
        primary_order.refresh_from_secondaries()

        return Response(
            {
                'message': f'{len(created_payments)} payments created successfully.',
                'total_paid': str(amount),
                'payments': PaymentSerializer(created_payments, many=True).data,
            },
            status=status.HTTP_201_CREATED
        )

    @action(detail=False, methods=['patch'], url_path='bulk-map-payments')
    def bulk_map_payments(self, request):
        """
        Bulk map unmapped payments to invoices and patients.

        - Multiple payments can be mapped to the same invoice in one request.
        - Each entry supports an optional `amount` field for partial mapping.
        If provided, only that amount is mapped; the remainder becomes a new
        unmapped payment entry.
        - If the total of mapped payments still exceeds the invoice's remaining
        balance, the excess is trimmed from the last entries first.
        - Trimmed portions are created as new unmapped payment entries.
        """
        data = request.data

        if not isinstance(data, list) or not data:
            return Response(
                {"detail": "Payload must be a non-empty list."},
                status=status.HTTP_400_BAD_REQUEST
            )

        payment_ids = [item.get("id")      for item in data if item.get("id")]
        patient_ids = [item.get("patient") for item in data if item.get("patient")]
        invoice_ids = [item.get("invoice") for item in data if item.get("invoice")]

        # ── Fetch all referenced objects in bulk ───────────────────────────────
        payments = {p.id: p for p in self.get_queryset().filter(id__in=payment_ids)}
        patients = set(Patient.objects.filter(id__in=patient_ids).values_list("id", flat=True))
        invoices = {inv.id: inv for inv in Invoice.objects.filter(id__in=invoice_ids)}

        # ── Validate all IDs exist before touching the DB ──────────────────────
        errors = {}
        missing_payments = set(payment_ids) - payments.keys()
        missing_patients = set(patient_ids) - patients
        missing_invoices = set(invoice_ids) - invoices.keys()

        if missing_payments: errors["payments_not_found"] = sorted(missing_payments)
        if missing_patients: errors["patients_not_found"] = sorted(missing_patients)
        if missing_invoices: errors["invoices_not_found"] = sorted(missing_invoices)

        # ── Validate custom amounts ────────────────────────────────────────────
        amount_errors = {}
        for item in data:
            raw_amount = item.get("amount")
            if raw_amount is None:
                continue
            payment = payments.get(item.get("id"))
            if not payment:
                continue  # already caught above
            try:
                requested = Decimal(str(raw_amount))
            except Exception:
                amount_errors[item.get("id")] = "Invalid amount format."
                continue
            if requested <= 0:
                amount_errors[item.get("id")] = "Amount must be greater than zero."
            elif requested > payment.amount:
                amount_errors[item.get("id")] = (
                    f"Requested amount {requested} exceeds payment amount {payment.amount}."
                )
        if amount_errors:
            errors["invalid_amounts"] = amount_errors

        if errors:
            return Response(errors, status=status.HTTP_404_NOT_FOUND)

        # ── Group request entries by invoice ───────────────────────────────────
        invoice_payment_map = {}
        for item in data:
            payment = payments.get(item.get("id"))
            invoice = invoices.get(item.get("invoice"))
            if not payment or not invoice:
                continue
            group = invoice_payment_map.setdefault(invoice.id, {"invoice": invoice, "entries": []})
            group["entries"].append((item, payment))

        # ── Process & write ────────────────────────────────────────────────────
        updated_payments = []
        new_payments     = []

        def _make_unmapped_copy(payment: Payment, amount: Decimal) -> Payment:
            """Return a new unsaved Payment with no invoice/patient (unmapped remainder)."""
            return Payment(
                amount=amount,
                method=payment.method,
                paid_date=payment.paid_date,
                reference=payment.reference,
                is_verified=payment.is_verified,
                patient=None,
                invoice=None,
                recorded_by=payment.recorded_by,
            )

        with transaction.atomic():
            locked_invoices = {
                inv.id: inv
                for inv in Invoice.objects.select_for_update().filter(id__in=invoice_ids)
            }
            for invoice_id, group in invoice_payment_map.items():
                invoice = locked_invoices[invoice_id]
                entries = group["entries"]

                # ── Apply per-entry custom amounts first ───────────────────────
                # If a custom amount is requested, split off the remainder as a
                # new unmapped payment before the invoice-cap logic runs.
                for item, payment in entries:
                    raw_amount = item.get("amount")
                    if raw_amount is None:
                        continue
                    requested = Decimal(str(raw_amount))
                    remainder = payment.amount - requested
                    if remainder > 0:
                        new_payments.append(_make_unmapped_copy(payment, amount=remainder))
                    payment.amount = requested  # trim in-place for cap logic below

                # ── Invoice-cap: trim excess from last entries first ───────────
                total_of_entries    = sum(p.amount for _, p in entries)
                remaining_to_create = total_of_entries - invoice.remaining_amount

                if remaining_to_create > 0:
                    cut = remaining_to_create
                    for item, payment in reversed(entries):
                        if cut <= 0:
                            break
                        deduct         = min(payment.amount, cut)
                        payment.amount -= deduct
                        cut            -= deduct
                        new_payments.append(_make_unmapped_copy(payment, amount=deduct))

                # ── Map trimmed (or untouched) entries to the invoice ──────────
                for item, payment in entries:
                    if payment.amount <= 0:
                        continue
                    payment.patient_id = item.get("patient")
                    payment.invoice_id = invoice_id
                    updated_payments.append(payment)

            Payment.objects.bulk_update(updated_payments, ["patient", "invoice", "amount"])
            Payment.objects.bulk_create(new_payments)

            affected_invoice_ids = {item.get("invoice") for item in data if item.get("invoice")}
            transaction.on_commit(lambda: [
                inv.recalculate_payments()
                for inv in Invoice.objects.filter(id__in=affected_invoice_ids)
            ])

        return Response(
            {
                "message": f"{len(updated_payments)} payments mapped successfully.",
                **({"remainder_payments_created": len(new_payments)} if new_payments else {}),
            },
            status=status.HTTP_200_OK
        )

    @action(detail=False,methods=["post"],url_path="auto-map")
    def auto_map(self, request):
        if is_customer_only(request.user):
            raise PermissionDenied("Customers cannot run payment auto-mapping.")
        MAX_SYNC_BATCH = 200
        if not isinstance(request.data, dict):
            raise ValidationError({"detail": "Payload must be an object."})

        payment_ids = request.data.get("payment_ids")
        preview_value = request.data.get("preview", False)
        if not isinstance(preview_value, bool):
            raise ValidationError({"preview": "Must be a boolean."})
        preview = preview_value

        if payment_ids is not None:
            if not isinstance(payment_ids, list) or not payment_ids:
                raise ValidationError({"payment_ids": "Must be a non-empty list of payment IDs."})
            if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in payment_ids):
                raise ValidationError({"payment_ids": "Every payment ID must be a positive integer."})
            payment_ids = list(dict.fromkeys(payment_ids))

        # Use the viewset queryset so customer scoping and API filters apply.
        queryset = self.get_queryset().filter(
            invoice__isnull=True,
            mapping_status__in=["UNMAPPED", "REVIEW"],
        ).order_by("id")
        if payment_ids:
            queryset = queryset.filter(id__in=payment_ids)

        total = queryset.count()
        if not preview and not payment_ids and total > MAX_SYNC_BATCH:
            return Response(
                {
                    "error": (
                        f"{total} payments match — that's over the {MAX_SYNC_BATCH} "
                        "sync limit. Run the auto_map_unmapped_payments celery task "
                        "for a full batch, or pass payment_ids / preview=true here."
                    )
                },
                status=400,
            )

        results = [PaymentMappingService(payment).run(dry_run=preview) for payment in queryset]
        summary = Counter(r["status"] for r in results)

        return Response(
            {
                "preview": preview,
                "processed": len(results),
                "summary": dict(summary),
                "results": results,
            }
        )
    
