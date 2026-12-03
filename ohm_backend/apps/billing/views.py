"""
apps/billing/views.py
─────────────────────
API views for the billing, quotation, order, and invoice domain.
"""

from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import CharField, Count, DateTimeField, IntegerField, Max, Min, Prefetch
from django.db.models.functions import Cast, Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .constants import BookingEntity, BookingStatus, PAYMENT_METHOD_NORMALIZE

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


# ---------------------------------------------------------------------------
# Quotation ViewSets
# ---------------------------------------------------------------------------

class LocationViewSet(viewsets.ModelViewSet):
    """Manage care locations inside the active tenant schema."""

    queryset = Location.objects.select_related("user").all()
    serializer_class = LocationSerializer
    filterset_fields = ("user", "location_type", "city", "state")
    search_fields = ("building_name", "address_line1", "locality", "city", "state", "postal_code")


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


class PatientDocumentViewSet(viewsets.ModelViewSet):
    """Manage patient documents and uploaded files inside the active tenant schema."""

    serializer_class = PatientDocumentSerializer
    queryset = PatientDocument.objects.select_related("patient", "uploaded_by").prefetch_related("files")
    parser_classes = (MultiPartParser, FormParser)
    filterset_fields = ("patient",)
    search_fields = ("title", "remarks", "patient__first_name", "patient__last_name", "patient__patient_id")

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

    search_fields = ("order_id", "patient__patient_id", "patient__first_name", "patient__last_name", "patient__phone")
    filterset_fields = ("patient", "booking_type", "booking_entity", "status")
    ordering_fields = ("created_at", "start_datetime", "end_datetime", "status", "total_bill")
    ordering = ("-created_at",)

    def _base_queryset(self):
        return PrimaryOrder.objects.select_related("patient", "user").prefetch_related(
            Prefetch("secondary_orders", queryset=SecondaryOrder.objects.select_related(
                "package", "venue", "service"
            ).prefetch_related("ternary_orders__package", "ternary_orders__service", "ternary_orders__venue"))
        )

    def get_queryset(self):
        qs = self._base_queryset()
        user = self.request.user
        if getattr(user, "is_customer", False):
            qs = qs.filter(user=user)
        params = self.request.query_params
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
        data["status"] = BookingStatus.LOBBY
        order = PrimaryOrder.objects.create(user=request.user, **data)
        patient = order.patient
        if not patient.is_registration_fees_paid and package.registration_fees > 0:
            SecondaryOrder.objects.create(
                primary_order=order, package=package, venue=venue, service=service,
                client_address=client_address, booking_type=package.package_type,
                start_datetime=order.start_datetime, end_datetime=order.start_datetime,
                subtotal=package.registration_fees, is_registration_fee=True, status=BookingStatus.LOBBY,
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
        for key, value in data.items():
            setattr(order, key, value)
        if order.start_datetime and order.end_datetime and order.start_datetime >= order.end_datetime:
            raise serializers.ValidationError({"end_datetime": "End datetime must be after start datetime."})
        order.save()
        latest = order.secondary_orders.filter(is_registration_fee=False).order_by("-end_datetime").first()
        package = package or (latest.package if latest else None)
        if package:
            venue = venue if venue is not None else (latest.venue if latest else None)
            service = service if service is not None else (latest.service if latest else None)
            client_address = client_address if client_address is not None else (latest.client_address if latest else None)
            parsed = DateParser.parse_dates(package.period, raw_dates) if raw_dates else None
            if parsed is not None:
                order.generate_secondary_from_random_dates(parsed, package=package, service=service, venue=venue, client_address=client_address, booking_type=package.package_type, prune=True)
            else:
                order.generate_secondary_full_range_dates(package=package, service=service, venue=venue, client_address=client_address, booking_type=package.package_type, prune=True)
        order = self._base_queryset().get(pk=order.pk)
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
        target.status = new_status
        target.status_locked = True
        target.save(update_fields=("status", "status_locked"))
        SecondaryOrderHelper.cascade_status_change(order, new_status, specific_secondary_id=secondary_id, specific_ternary_id=ternary_id)
        return Response({"order_id": target.pk, "new_status": new_status})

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
        create_serializer.context["secondary_order"] = secondary
        create_serializer.validate(values)
        ternary = create_serializer.save(secondary_order=secondary)
        secondary.recalculate_subtotal()
        return Response(TernaryOrderSerializer(ternary, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)


class SecondaryOrderViewSet(viewsets.ModelViewSet):
    """Manage individual billing periods and their service line items."""

    serializer_class = SecondaryOrderSerializer
    filterset_fields = ("primary_order", "status", "start_datetime", "end_datetime", "is_registration_fee")
    search_fields = ("order_id", "primary_order__order_id", "primary_order__patient__first_name", "primary_order__patient__last_name")
    ordering_fields = ("start_datetime", "end_datetime", "status", "subtotal", "created_at")

    def get_queryset(self):
        qs = SecondaryOrder.objects.select_related("primary_order__patient", "primary_order__user", "package", "venue", "service").prefetch_related("ternary_orders__package", "ternary_orders__venue", "ternary_orders__service")
        if getattr(self.request.user, "is_customer", False):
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

    def perform_update(self, serializer):
        obj = serializer.save()
        if obj.primary_order_id:
            obj.primary_order.refresh_from_secondaries(sync_dates=True)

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
    def get(self, request, *args, **kwargs):
        return self._handle(request.query_params)

    def post(self, request, *args, **kwargs):
        return self._handle(request.data)

    def _handle(self, data):
        serializer = MonthAvailabilityRequestSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        get_object_or_404(Patient, pk=values["patient_id"])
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
        ids = request.data.get("ids", [])
        action_name = request.data.get("action")
        choices = {"APPROVE": BookingStatus.BOOKED, "REJECT": BookingStatus.CANCELLED, "HOLD": BookingStatus.HOLD}
        if action_name not in choices or not isinstance(ids, list) or not ids:
            return Response({"detail": "Provide ids and a valid action (APPROVE, REJECT, HOLD)."}, status=status.HTTP_400_BAD_REQUEST)
        rows = order.secondary_orders.filter(pk__in=ids).exclude(is_registration_fee=True)
        if not rows.exists():
            return Response({"detail": "No matching secondary orders found."}, status=status.HTTP_404_NOT_FOUND)
        rows.update(status=choices[action_name], status_locked=True, updated_at=timezone.now())
        order.refresh_from_secondaries()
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
        return Response(InvoiceSerializer(invoice).data, status=status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# Invoice & Payment ViewSets
# ---------------------------------------------------------------------------

class InvoiceViewSet(viewsets.ModelViewSet):
    queryset = Invoice.objects.select_related(
        "patient", "user", "quote", "secondary_order", "ternary_order",
        "venue", "service", "resource"
    ).prefetch_related("items", "payments")
    serializer_class = InvoiceSerializer
    filterset_fields = ("status", "invoice_type_tag", "booking_entity", "is_interstate", "patient")
    search_fields = ("invoice_number", "customer_name", "buyer_email", "gstin", "patient__first_name", "patient__last_name")

    @action(detail=True, methods=["post"])
    def issue(self, request, pk=None):
        """Issue a draft invoice."""
        invoice = self.get_object()
        invoice = issue_invoice(invoice)
        return Response(InvoiceSerializer(invoice).data)

    @action(detail=True, methods=["post"], url_path="raise")
    def raise_invoice(self, request, pk=None):
        """Alias for issue to match platform invoice conventions."""
        return self.issue(request, pk=pk)

    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        """Mark an invoice as VOID."""
        invoice = self.get_object()
        invoice = void_invoice(invoice)
        return Response(InvoiceSerializer(invoice).data)

    @action(detail=True, methods=["post"])
    def recalculate(self, request, pk=None):
        """Recalculate line item totals and payments."""
        invoice = self.get_object()
        invoice.recalculate_from_items()
        invoice.recalculate_payments()
        return Response(InvoiceSerializer(invoice).data)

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


class PaymentViewSet(viewsets.ModelViewSet):
    queryset = Payment.objects.select_related("invoice", "patient")
    serializer_class = PaymentSerializer
    filterset_fields = ("method", "is_verified", "mapping_status", "patient", "invoice")
    search_fields = (
        "reference", "gateway_order_id", "gateway_payment_id",
        "patient__first_name", "patient__last_name", "invoice__invoice_number",
    )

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
