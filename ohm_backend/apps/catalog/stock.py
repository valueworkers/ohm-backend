from django.db.models import Case, F, IntegerField, OuterRef, Subquery, Sum, When
from django.db.models.functions import Coalesce
from rest_framework.filters import OrderingFilter


def with_stock_totals(queryset, *, variant=False):
    from .models import VenueStock

    def summed(stocks, field):
        return Coalesce(Subquery(
            stocks.order_by().values("resource_id").annotate(value=Sum(field)).values("value"),
            output_field=IntegerField(),
        ), 0)

    if variant:
        specific = VenueStock.objects.filter(variant_id=OuterRef("pk"))
        default = VenueStock.objects.filter(resource_id=OuterRef("resource_id"), variant__isnull=True)
    else:
        specific = VenueStock.objects.filter(resource_id=OuterRef("pk"))
    for name, field in (("_physical", "physical_quantity"), ("_allocated", "allocated_quantity")):
        expr = summed(specific, field)
        if variant:
            expr = Case(When(option_values={}, then=summed(default, field)), default=expr, output_field=IntegerField())
        queryset = queryset.annotate(**{name: expr})
    return queryset.annotate(_available=F("_physical") - F("_allocated"))


class StockOrderingFilter(OrderingFilter):
    def get_ordering(self, request, queryset, view):
        ordering = super().get_ordering(request, queryset, view)
        if not ordering:
            return ordering
        aliases = {"total_quantity": "_physical", "available_quantity": "_available"}
        return [
            ("-" if field.startswith("-") else "") + aliases.get(field.lstrip("-"), field.lstrip("-"))
            for field in ordering
        ]
