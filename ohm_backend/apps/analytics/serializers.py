from rest_framework import serializers

from apps.billing.models import Invoice
from apps.billing.utils import resolve_invoice_location_info


class SalaryPeriodSerializer(serializers.Serializer):
    """One pay period row for an employee."""

    start_date = serializers.DateField()
    end_date = serializers.DateField()
    calendar_days = serializers.IntegerField()
    total_payable_days = serializers.DecimalField(max_digits=10, decimal_places=2)
    total_unpaid_days = serializers.DecimalField(max_digits=10, decimal_places=2)
    attendance_pct = serializers.DecimalField(max_digits=10, decimal_places=2)
    salary = serializers.DecimalField(max_digits=12, decimal_places=2)
    total_salary = serializers.DecimalField(max_digits=12, decimal_places=2)
    payment_status = serializers.CharField(allow_null=True)
    amount_paid = serializers.DecimalField(max_digits=12, decimal_places=2)
    excess_balance = serializers.DecimalField(max_digits=12, decimal_places=2)


class EmployeeSalaryAnalysisSerializer(serializers.Serializer):
    """One employee with all their salary periods nested."""

    id = serializers.IntegerField()
    emp_id = serializers.CharField(allow_null=True)
    first_name = serializers.CharField()
    middle_name = serializers.CharField(allow_null=True, required=False)
    last_name = serializers.CharField(allow_null=True, required=False)
    mobile_number = serializers.CharField(allow_null=True, required=False)
    status = serializers.BooleanField()
    periods = SalaryPeriodSerializer(many=True)


class AttendanceDaySerializer(serializers.Serializer):
    def to_representation(self, instance):
        return instance


class UserAttendanceSerializer(serializers.Serializer):
    user = serializers.IntegerField()
    attendance = serializers.SerializerMethodField()

    def get_attendance(self, obj):
        return obj.get("attendance", {})


class MonthlyAnalyticsRowSerializer(serializers.Serializer):
    month = serializers.CharField()
    invoice_value = serializers.FloatField()
    amt_collected = serializers.FloatField()
    balance = serializers.FloatField()
    collection_pct = serializers.FloatField(allow_null=True)
    paid_invoices = serializers.IntegerField()
    partially_paid_invoices = serializers.IntegerField()
    unpaid_invoices = serializers.IntegerField()
    overdue_invoices = serializers.IntegerField()
    generated_invoices = serializers.IntegerField()
    unmapped_count = serializers.IntegerField()
    unmapped_amount = serializers.FloatField()
    bookings_starting = serializers.IntegerField()
    bookings_ending = serializers.IntegerField()


class MonthlyAnalyticsSummarySerializer(serializers.Serializer):
    total_invoice_value = serializers.FloatField()
    total_amt_collected = serializers.FloatField()
    total_balance = serializers.FloatField()
    collection_pct = serializers.FloatField(allow_null=True)
    total_paid_invoices = serializers.IntegerField()
    total_partially_paid_invoices = serializers.IntegerField()
    total_unpaid_invoices = serializers.IntegerField()
    total_overdue_invoices = serializers.IntegerField()
    total_generated_invoices = serializers.IntegerField()
    total_unmapped_count = serializers.IntegerField()
    total_unmapped_amount = serializers.FloatField()
    total_bookings_starting = serializers.IntegerField()
    total_bookings_ending = serializers.IntegerField()


class MonthlyAnalyticsResponseSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    month = serializers.IntegerField()
    year_type = serializers.CharField()
    rows = MonthlyAnalyticsRowSerializer(many=True)
    summary = MonthlyAnalyticsSummarySerializer()


class InvoiceListSerializer(serializers.ModelSerializer):
    patient_name = serializers.CharField(
        source="patient.get_full_name",
        read_only=True,
    )
    user_email = serializers.EmailField(
        source="user.email",
        read_only=True,
    )

    booking_order_id = serializers.SerializerMethodField()
    booking_venue = serializers.SerializerMethodField()
    booking_type = serializers.SerializerMethodField()
    locality = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()
    booking_service = serializers.SerializerMethodField()
    booking_package = serializers.SerializerMethodField()
    issue_date = serializers.DateField(read_only=True)

    def _location_info(self, obj):
        if not hasattr(obj, "_cached_location_info"):
            obj._cached_location_info = resolve_invoice_location_info(obj)
        return obj._cached_location_info

    def get_booking_order_id(self, obj):
        if obj.secondary_order_id:
            return obj.secondary_order.order_id
        if obj.ternary_order_id:
            return obj.ternary_order.order_id
        return None

    def get_booking_venue(self, obj):
        if obj.secondary_order_id and obj.secondary_order.venue_id:
            return obj.secondary_order.venue.name
        if obj.ternary_order_id and obj.ternary_order.venue_id:
            return obj.ternary_order.venue.name
        if obj.venue_id:
            return obj.venue.name
        return None

    def get_booking_type(self, obj):
        return self._location_info(obj)["booking_type"]

    def get_locality(self, obj):
        return self._location_info(obj)["locality"]

    def get_location(self, obj):
        return self._location_info(obj)["location"]

    def get_booking_service(self, obj):
        if obj.secondary_order_id:
            return obj.secondary_order.booking_service
        if obj.ternary_order_id:
            return obj.ternary_order.booking_service
        if obj.service_id:
            return obj.service.name
        return None

    def get_booking_package(self, obj):
        if obj.secondary_order_id:
            return obj.secondary_order.booking_package
        if obj.ternary_order_id:
            return obj.ternary_order.booking_package
        return None

    class Meta:
        model = Invoice
        fields = (
            "id",
            "invoice_number",
            "booking_order_id",
            "booking_venue",
            "booking_type",
            "locality",
            "location",
            "booking_service",
            "booking_package",
            "secondary_order",
            "ternary_order",
            "patient",
            "patient_name",
            "user",
            "user_email",
            "period_start",
            "period_end",
            "total_amount",
            "paid_amount",
            "remaining_amount",
            "status",
            "due_date",
            "issue_date",
        )
