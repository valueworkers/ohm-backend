"""Quantity-weighted purchase prices based on receipt invoice dates."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, OuterRef, Subquery, Sum
from django.utils import timezone


def month_bounds(today=None):
    today = today or timezone.localdate()
    current_start = today.replace(day=1)
    previous_start = (current_start - timedelta(days=1)).replace(day=1)
    return previous_start, current_start, today + timedelta(days=1)


def with_price_trends(queryset, *, today=None):
    from .models import StockReceipt

    previous_start, current_start, end = month_bounds(today)
    money = DecimalField(max_digits=24, decimal_places=8)

    def weighted_average(start, stop):
        receipts = StockReceipt.objects.filter(
            stock__resource_id=OuterRef("pk"),
            invoice_date__gte=start,
            invoice_date__lt=stop,
        ).order_by().values("stock__resource_id").annotate(
            cost=Sum(F("quantity") * F("unit_cost")),
            units=Sum("quantity"),
        ).annotate(
            average=ExpressionWrapper(F("cost") / F("units"), output_field=money),
        ).values("average")
        return Subquery(receipts[:1], output_field=money)

    return queryset.annotate(
        _previous_price=weighted_average(previous_start, current_start),
        _current_price=weighted_average(current_start, end),
    )


def resource_price_trend(resource):
    if not hasattr(resource, "_previous_price"):
        prices = with_price_trends(type(resource).objects.filter(pk=resource.pk)).values(
            "_previous_price", "_current_price",
        ).first() or {}
        previous, current = prices.get("_previous_price"), prices.get("_current_price")
    else:
        previous, current = resource._previous_price, resource._current_price

    change = None
    if previous is not None and previous != 0 and current is not None:
        change = (current - previous) / previous * Decimal("100")

    def formatted(value):
        return format(value, ".2f") if value is not None else None

    return {
        "previous_month_avg": formatted(previous),
        "current_month_avg": formatted(current),
        "percentage_change": formatted(change),
        "trend": (
            "unavailable" if change is None else
            "increase" if change > 0 else
            "decrease" if change < 0 else "unchanged"
        ),
    }
