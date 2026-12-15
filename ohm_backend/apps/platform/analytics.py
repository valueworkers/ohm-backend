"""Cross-tenant aggregation helpers for the Platform Home Dashboard and Platform Analytics APIs."""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce, TruncMonth
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context
from rest_framework.exceptions import ValidationError

from apps.accounts.models import EmployeeProfile, StaffForHire
from apps.billing.constants import BookingStatus
from apps.billing.models import (
    Patient,
    Payment as TenantPayment,
    PrimaryOrder,
)
from apps.catalog.models import Resource, Service, Venue

from .models import (
    Booking as PlatformBooking,
    Payment as PlatformPayment,
    Subscription,
    Tenant,
    TenantProvisioning,
)

ZERO = Decimal("0.00")
VALID_PERIODS = {"all", "daily", "weekly", "monthly", "quarterly", "yearly"}


def resolve_date_range(period=None, start_date_raw=None, end_date_raw=None):
    """Parse optional period and YYYY-MM-DD boundary overrides.

    Defaults to ``period="all"`` (unbounded) when neither ``period`` nor explicit
    dates are provided so platform snapshots reflect cumulative totals.
    """
    period_value = (period or "all").strip().lower()
    if period_value not in VALID_PERIODS:
        raise ValidationError(
            {"period": "Use all, daily, weekly, monthly, quarterly, or yearly."}
        )

    today = timezone.localdate()
    start = end = None
    if period_value == "daily":
        start = end = today
    elif period_value == "weekly":
        start, end = today - timedelta(days=today.weekday()), today
    elif period_value == "monthly":
        start, end = today.replace(day=1), today
    elif period_value == "quarterly":
        q_start_month = ((today.month - 1) // 3) * 3 + 1
        start, end = today.replace(month=q_start_month, day=1), today
    elif period_value == "yearly":
        start, end = today.replace(month=1, day=1), today

    try:
        if start_date_raw:
            start = date.fromisoformat(start_date_raw)
        if end_date_raw:
            end = date.fromisoformat(end_date_raw)
    except ValueError:
        raise ValidationError({"date": "Dates must use YYYY-MM-DD."})

    if start and end and start > end:
        raise ValidationError({"date": "start_date must be on or before end_date."})

    return period_value, start, end


def _apply_date_bounds(queryset, field_name, start_date, end_date):
    """Apply optional inclusive date bounds to a queryset."""
    if start_date:
        queryset = queryset.filter(**{f"{field_name}__gte": start_date})
    if end_date:
        queryset = queryset.filter(**{f"{field_name}__lte": end_date})
    return queryset


def _tenant_schema_ready(schema_name: str) -> bool:
    """Return True when the tenant schema exists and core tenant tables are migrated."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS(SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = %s AND table_name = 'billing_primaryorder')",
            [schema_name],
        )
        return bool(cursor.fetchone()[0])


def _collect_vendor_names():
    """Return normalized distinct vendor names across StaffForHire and vendor employees."""
    hire_names = StaffForHire.objects.filter(is_active=True).values_list(
        "vendor_name", flat=True
    )
    emp_names = EmployeeProfile.objects.filter(
        category=EmployeeProfile.EmployeeCategory.VENDOR,
        user__is_deleted=False,
    ).values_list("vendor_name", flat=True)

    normalized = set()
    for raw in (*hire_names, *emp_names):
        cleaned = (raw or "").strip().lower()
        if cleaned:
            normalized.add(cleaned)
    return normalized


def collect_tenant_metrics(tenant, *, start_date=None, end_date=None, include_details=False):
    """Collect operational counts and financial totals inside a single tenant schema."""
    base = {
        "id": tenant.pk,
        "name": tenant.name,
        "schema_name": tenant.schema_name,
        "status": tenant.status,
        "created_at": tenant.created_at,
        "schema_ready": False,
        "total_bookings": 0,
        "booking_value": ZERO,
        "amount_collected": ZERO,
        "patients": 0,
        "employees": 0,
        "services": 0,
        "vendors": 0,
        "venues": 0,
        "resources": 0,
        "staff_for_hire": 0,
    }
    if not _tenant_schema_ready(tenant.schema_name):
        if include_details:
            base["bookings_by_status"] = {}
            base["monthly_revenue"] = []
            base["recent_bookings"] = []
        return base

    User = get_user_model()
    with schema_context(tenant.schema_name):
        orders_qs = _apply_date_bounds(
            PrimaryOrder.objects.all(), "created_at__date", start_date, end_date
        )
        order_agg = orders_qs.aggregate(
            total_bookings=Count("id"),
            booking_value=Coalesce(
                Sum("total_bill", filter=~Q(status=BookingStatus.CANCELLED)),
                ZERO,
            ),
        )

        payments_qs = _apply_date_bounds(
            TenantPayment.objects.filter(is_verified=True),
            "paid_date__date",
            start_date,
            end_date,
        )
        amount_collected = payments_qs.aggregate(total=Coalesce(Sum("amount"), ZERO))["total"]

        vendor_names = _collect_vendor_names()
        staff_for_hire_count = StaffForHire.objects.filter(is_active=True).count()

        metrics = {
            **base,
            "schema_ready": True,
            "total_bookings": order_agg["total_bookings"],
            "booking_value": order_agg["booking_value"],
            "amount_collected": amount_collected,
            "patients": Patient.objects.filter(is_deleted=False).count(),
            "employees": User.objects.employees().filter(is_deleted=False).count(),
            "services": Service.objects.filter(is_deleted=False).count(),
            "vendors": len(vendor_names),
            "venues": Venue.objects.filter(is_deleted=False).count(),
            "resources": Resource.objects.filter(is_deleted=False).count(),
            "staff_for_hire": staff_for_hire_count,
        }

        if include_details:
            status_rows = (
                orders_qs.values("status")
                .annotate(count=Count("id"), value=Coalesce(Sum("total_bill"), ZERO))
                .order_by("status")
            )
            metrics["bookings_by_status"] = {
                row["status"]: {"count": row["count"], "value": row["value"]}
                for row in status_rows
            }
            monthly_rows = (
                payments_qs.annotate(month=TruncMonth("paid_date"))
                .values("month")
                .annotate(amount_collected=Coalesce(Sum("amount"), ZERO), payments_count=Count("id"))
                .order_by("month")
            )
            metrics["monthly_revenue"] = [
                {
                    "month": row["month"].strftime("%Y-%m") if row["month"] else None,
                    "amount_collected": row["amount_collected"],
                    "payments_count": row["payments_count"],
                }
                for row in monthly_rows
            ]
            recent_orders = (
                orders_qs.select_related("patient")
                .order_by("-created_at")[:10]
            )
            metrics["recent_bookings"] = [
                {
                    "id": order.pk,
                    "order_id": order.order_id,
                    "patient_name": order.patient.get_full_name() if order.patient_id else "",
                    "booking_entity": order.booking_entity,
                    "booking_type": order.booking_type,
                    "status": order.status,
                    "total_bill": order.total_bill,
                    "start_datetime": order.start_datetime,
                    "end_datetime": order.end_datetime,
                    "created_at": order.created_at,
                }
                for order in recent_orders
            ]

        return metrics


def _get_control_plane_summary(
    *, start_date=None, end_date=None, tenant_ids=None, owner_user=None
):
    """Compute public-schema tenant, lobby, subscription, and platform billing aggregates."""
    public_schema = get_public_schema_name()
    with schema_context(public_schema):
        all_tenants = Tenant.objects.exclude(schema_name=public_schema)
        if tenant_ids is not None:
            all_tenants = all_tenants.filter(pk__in=tenant_ids)

        tenant_status_counts = {
            choice: 0 for choice in Tenant.Status.values
        }
        for row in all_tenants.values("status").annotate(count=Count("id")):
            tenant_status_counts[row["status"]] = row["count"]

        provisioning_qs = TenantProvisioning.objects.all()
        if tenant_ids is not None:
            if owner_user is not None:
                provisioning_qs = provisioning_qs.filter(
                    Q(tenant_id__in=tenant_ids) | Q(applicant=owner_user)
                )
            else:
                provisioning_qs = provisioning_qs.filter(tenant_id__in=tenant_ids)

        lobby_counts = {
            choice: 0 for choice in TenantProvisioning.Status.values
        }
        for row in provisioning_qs.values("status").annotate(count=Count("id")):
            lobby_counts[row["status"]] = row["count"]

        subscriptions_qs = Subscription.objects.all()
        if tenant_ids is not None:
            subscriptions_qs = subscriptions_qs.filter(tenant_id__in=tenant_ids)

        sub_counts = {
            choice: 0 for choice in Subscription.Status.values
        }
        for row in subscriptions_qs.values("status").annotate(count=Count("id")):
            sub_counts[row["status"]] = row["count"]

        platform_payments_qs = PlatformPayment.objects.filter(
            status=PlatformPayment.Status.SUCCEEDED
        )
        if tenant_ids is not None:
            platform_payments_qs = platform_payments_qs.filter(tenant_id__in=tenant_ids)
        platform_payments_qs = _apply_date_bounds(
            platform_payments_qs,
            "paid_at__date",
            start_date,
            end_date,
        )
        platform_revenue = platform_payments_qs.aggregate(
            total=Coalesce(Sum("amount"), ZERO)
        )["total"]

        platform_bookings_qs = PlatformBooking.objects.all()
        if tenant_ids is not None:
            platform_bookings_qs = platform_bookings_qs.filter(tenant_id__in=tenant_ids)
        platform_bookings_qs = _apply_date_bounds(
            platform_bookings_qs,
            "created_at__date",
            start_date,
            end_date,
        )

        recent_requests = list(
            provisioning_qs.filter(status=TenantProvisioning.Status.SUBMITTED)
            .select_related("applicant", "requested_plan")
            .order_by("-created_at")[:5]
        )
        recent_lobby = [
            {
                "id": str(req.pk),
                "organization_name": req.organization_name,
                "slug": req.slug,
                "applicant_email": req.applicant.email if req.applicant_id else "",
                "requested_plan": req.requested_plan.name if req.requested_plan_id else None,
                "status": req.status,
                "created_at": req.created_at,
            }
            for req in recent_requests
        ]

        return {
            "total_tenants": sum(tenant_status_counts.values()),
            "tenants_by_status": tenant_status_counts,
            "lobby_by_status": lobby_counts,
            "lobby_pending": lobby_counts.get(TenantProvisioning.Status.SUBMITTED, 0),
            "subscriptions_by_status": sub_counts,
            "platform_billing": {
                "active_subscriptions": sub_counts.get(Subscription.Status.ACTIVE, 0),
                "trial_subscriptions": sub_counts.get(Subscription.Status.TRIAL, 0),
                "platform_revenue_collected": platform_revenue,
                "platform_bookings_count": platform_bookings_qs.count(),
            },
            "recent_onboarding_requests": recent_lobby,
        }


def get_platform_snapshot(
    *,
    tenant_filter=None,
    status_filter=None,
    start_date=None,
    end_date=None,
    tenant_ids=None,
    owner_user=None,
):
    """Aggregate public control-plane metrics and cross-tenant operational metrics."""
    public_schema = get_public_schema_name()
    control_plane = _get_control_plane_summary(
        start_date=start_date,
        end_date=end_date,
        tenant_ids=tenant_ids,
        owner_user=owner_user,
    )

    with schema_context(public_schema):
        tenants_qs = Tenant.objects.exclude(schema_name=public_schema).order_by("name", "id")
        if tenant_ids is not None:
            tenants_qs = tenants_qs.filter(pk__in=tenant_ids)
        if status_filter:
            tenants_qs = tenants_qs.filter(status=status_filter)
        if tenant_filter:
            if str(tenant_filter).isdigit():
                tenants_qs = tenants_qs.filter(pk=int(tenant_filter))
            else:
                tenants_qs = tenants_qs.filter(schema_name__iexact=str(tenant_filter).strip())
        tenants = list(tenants_qs)

    tenant_rows = []
    totals = {
        "booking_value": ZERO,
        "amount_collected": ZERO,
        "total_bookings": 0,
        "patients": 0,
        "employees": 0,
        "services": 0,
        "vendors": 0,
        "venues": 0,
        "resources": 0,
        "staff_for_hire": 0,
    }

    for tenant in tenants:
        row = collect_tenant_metrics(tenant, start_date=start_date, end_date=end_date)
        tenant_rows.append(row)
        totals["booking_value"] += row["booking_value"]
        totals["amount_collected"] += row["amount_collected"]
        for key in (
            "total_bookings",
            "patients",
            "employees",
            "services",
            "vendors",
            "venues",
            "resources",
            "staff_for_hire",
        ):
            totals[key] += row[key]

    return {
        "control_plane": control_plane,
        "totals": totals,
        "tenants": tenant_rows,
        "matched_tenants_count": len(tenant_rows),
    }
