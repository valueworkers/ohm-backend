from __future__ import annotations

import re
import calendar
from datetime import date, time, datetime, timedelta
from typing import Optional
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.db.models import Prefetch, QuerySet, Q
from django.db import transaction

from .constants import BookingStatus, BookingType, PeriodChoices
from .models import PrimaryOrder, SecondaryOrder, TernaryOrder, Payment, Invoice


def extract_locality_from_address(client_address) -> Optional[str]:
    """Extract a locality string from a dict-shaped client_address, if present."""
    if isinstance(client_address, dict):
        locality = client_address.get("locality")
        return str(locality).strip() or None if locality else None
    return None


def format_client_address(client_address) -> Optional[str]:
    """Return a clean string representation for a dict or string client_address."""
    if isinstance(client_address, dict):
        parts = [
            client_address.get("building_name"),
            client_address.get("address_line1") or client_address.get("line1"),
            client_address.get("address_line2") or client_address.get("line2"),
            client_address.get("locality"),
            client_address.get("city"),
            client_address.get("state"),
            client_address.get("postal_code") or client_address.get("pincode"),
        ]
        joined = ", ".join(str(part).strip() for part in parts if part)
        return joined or None
    if isinstance(client_address, str):
        return client_address.strip() or None
    return None


def resolve_venue_location_info(venue, *, client_address=None, booking_type=None) -> dict:
    """
    Resolve (booking_type, locality, location) uniformly from a Venue/Location,
    falling back to client_address and booking_type/service_type.
    """
    loc_obj = getattr(venue, "location", None) if venue else None
    resolved_type = booking_type or (getattr(loc_obj, "location_type", None) if loc_obj else None)
    locality = (getattr(loc_obj, "locality", None) or None) if loc_obj else None
    if not locality and client_address is not None:
        locality = extract_locality_from_address(client_address)
    full_loc = loc_obj.full_address() if loc_obj else None
    if not full_loc and client_address is not None:
        full_loc = format_client_address(client_address)
    return {
        "booking_type": resolved_type or None,
        "locality": locality,
        "location": full_loc,
    }


def resolve_order_location_info(order, *, fallback_venue=None, fallback_type=None) -> dict:
    """Resolve (booking_type, locality, location) for a SecondaryOrder or TernaryOrder."""
    if order is None:
        return resolve_venue_location_info(fallback_venue, booking_type=fallback_type)
    venue = getattr(order, "venue", None) or fallback_venue
    client_address = getattr(order, "client_address", None)
    booking_type = getattr(order, "booking_type", None) or fallback_type
    return resolve_venue_location_info(
        venue,
        client_address=client_address,
        booking_type=booking_type,
    )


def resolve_invoice_location_info(invoice) -> dict:
    """Resolve (booking_type, locality, location) for an Invoice."""
    if invoice is None:
        return {"booking_type": None, "locality": None, "location": None}
    secondary = getattr(invoice, "secondary_order", None)
    if secondary is not None:
        primary = getattr(secondary, "primary_order", None)
        return resolve_order_location_info(
            secondary,
            fallback_venue=getattr(invoice, "venue", None),
            fallback_type=getattr(primary, "booking_type", None),
        )
    ternary = getattr(invoice, "ternary_order", None)
    if ternary is not None:
        return resolve_order_location_info(
            ternary,
            fallback_venue=getattr(invoice, "venue", None),
        )
    venue = getattr(invoice, "venue", None)
    if venue is not None:
        return resolve_venue_location_info(venue)
    service = getattr(invoice, "service", None)
    if service is not None:
        return {
            "booking_type": getattr(service, "service_type", None) or None,
            "locality": None,
            "location": getattr(service, "address", None) or None,
        }
    return {"booking_type": None, "locality": None, "location": None}


def resolve_invoice_address(entity, venue) -> Optional[str]:
    """Match vaishnavi_medicare's _resolve_location helper for Invoice.booking['address']."""
    booking_type = getattr(entity, "booking_type", None)
    client_address = getattr(entity, "client_address", None)
    if booking_type == BookingType.CLIENT_SIDE:
        return client_address
    if booking_type == BookingType.IN_HOUSE:
        return venue.name if venue else None
    return client_address or (venue.name if venue else None)


def _location_q(paths: dict, *, booking_type=None, locality=None, location=None) -> Q:
    """Build a combined Q object for booking_type, locality, and location across ORM paths."""
    q = Q()
    if booking_type:
        type_q = Q()
        for field in paths.get("booking_type", ()):
            type_q |= Q(**{f"{field}__iexact": booking_type})
        q &= type_q
    if locality:
        loc_q = Q()
        for field in paths.get("locality", ()):
            loc_q |= Q(**{f"{field}__icontains": locality})
        q &= loc_q
    if location is not None and location != "":
        id_q = Q()
        for field in paths.get("location", ()):
            id_q |= Q(**{field: location})
        q &= id_q
    return q


INVOICE_LOCATION_PATHS = {
    "booking_type": (
        "secondary_order__booking_type",
        "secondary_order__primary_order__booking_type",
        "ternary_order__booking_type",
        "venue__location__location_type",
        "service__service_type",
    ),
    "locality": (
        "secondary_order__venue__location__locality",
        "ternary_order__venue__location__locality",
        "venue__location__locality",
    ),
    "location": (
        "secondary_order__venue__location_id",
        "ternary_order__venue__location_id",
        "venue__location_id",
    ),
}

PAYMENT_LOCATION_PATHS = {
    key: tuple(f"invoice__{field}" for field in fields)
    for key, fields in INVOICE_LOCATION_PATHS.items()
}

PRIMARY_ORDER_LOCATION_PATHS = {
    "booking_type": ("booking_type",),
    "locality": (
        "secondary_orders__venue__location__locality",
        "secondary_orders__ternary_orders__venue__location__locality",
    ),
    "location": (
        "secondary_orders__venue__location_id",
        "secondary_orders__ternary_orders__venue__location_id",
    ),
}

SECONDARY_ORDER_LOCATION_PATHS = {
    "booking_type": ("booking_type",),
    "locality": (
        "venue__location__locality",
        "ternary_orders__venue__location__locality",
    ),
    "location": (
        "venue__location_id",
        "ternary_orders__venue__location_id",
    ),
}

TERNARY_ORDER_LOCATION_PATHS = {
    "booking_type": ("booking_type",),
    "locality": ("venue__location__locality",),
    "location": ("venue__location_id",),
}


def apply_location_filters(queryset, paths: dict, *, booking_type=None, locality=None, location=None):
    """Filter a queryset by optional booking_type, locality, and location id."""
    if not (booking_type or locality or (location is not None and location != "")):
        return queryset
    q = _location_q(paths, booking_type=booking_type, locality=locality, location=location)
    return queryset.filter(q).distinct()


class DateParser:
    """Centralized date parsing for DAILY and HOURLY packages."""

    @staticmethod
    def parse_dates(period_type: str, raw_dates):
        if period_type == PeriodChoices.DAILY:
            return DateParser._parse_daily(raw_dates)
        elif period_type == PeriodChoices.HOURLY:
            return DateParser._parse_hourly(raw_dates)
        else:
            raise ValidationError(
                {"package": f"Unsupported period type: {period_type}"}
            )

    @staticmethod
    def _parse_daily(raw_dates) -> list:
        if not isinstance(raw_dates, list):
            raise ValidationError(
                {"dates": "For DAILY package, 'dates' must be a list of ISO date strings."}
            )
        try:
            return [date.fromisoformat(d) for d in raw_dates]
        except ValueError:
            raise ValidationError(
                {"dates": "Invalid date format. Use YYYY-MM-DD."}
            )

    @staticmethod
    def _parse_hourly(raw_dates) -> dict:
        if not isinstance(raw_dates, dict):
            raise ValidationError(
                {"dates": "For HOURLY package, 'dates' must be a dictionary."}
            )
        try:
            return {
                date.fromisoformat(d): [time.fromisoformat(t) for t in slots]
                for d, slots in raw_dates.items()
            }
        except ValueError:
            raise ValidationError(
                {"dates": "Invalid date or time format. Use YYYY-MM-DD and HH:MM:SS."}
            )

    @staticmethod
    def extract_datetime_bounds(period_type: str, parsed_dates) -> tuple:
        if period_type == PeriodChoices.DAILY:
            min_date = min(parsed_dates)
            max_date = max(parsed_dates)
            start_dt = timezone.make_aware(datetime.combine(min_date, time.min))
            end_dt = timezone.make_aware(datetime.combine(max_date, time.max))
        elif period_type == PeriodChoices.HOURLY:
            all_dates = list(parsed_dates.keys())
            min_date = min(all_dates)
            max_date = max(all_dates)
            start_dt = timezone.make_aware(datetime.combine(min_date, time.min))
            end_dt = timezone.make_aware(datetime.combine(max_date, time.max))
        else:
            raise ValueError(f"Unsupported period type: {period_type}")
        return start_dt, end_dt


class OrderQuerySet(QuerySet):
    """Custom QuerySet for PrimaryOrder."""

    def with_related(self):
        return self.select_related(
            "patient", "user"
        ).prefetch_related(
            Prefetch(
                "secondary_orders",
                queryset=SecondaryOrder.objects.select_related(
                    "venue", "venue__location", "service", "package"
                ).prefetch_related(
                    "ternary_orders__venue",
                    "ternary_orders__venue__location",
                    "ternary_orders__service",
                    "ternary_orders__package",
                ),
            )
        )

    def exclude_status(self, statuses: list):
        return self.exclude(status__in=statuses)

    def filter_by_status(self, statuses: list):
        return self.filter(status__in=statuses)

    def active(self):
        return self.exclude_status([BookingStatus.LOBBY, BookingStatus.HOLD])

    def pending(self):
        return self.filter_by_status([BookingStatus.LOBBY, BookingStatus.HOLD])

    def by_timeframe(self, timeframe: str):
        now = timezone.now()
        if timeframe == "ongoing":
            return self.filter(start_datetime__lte=now, end_datetime__gte=now)
        elif timeframe == "upcoming":
            return self.filter(start_datetime__gt=now)
        elif timeframe == "past":
            return self.filter(end_datetime__lt=now)
        return self


class SecondaryOrderHelper:
    """Helper methods for SecondaryOrder operations."""

    @staticmethod
    def get_matching_secondary_order(
        primary_order: PrimaryOrder,
        start_dt: datetime,
        end_dt: datetime,
    ) -> SecondaryOrder:
        try:
            return primary_order.secondary_orders.get(
                is_registration_fee=False,
                start_datetime__lte=start_dt,
                end_datetime__gte=end_dt,
            )
        except SecondaryOrder.DoesNotExist:
            raise SecondaryOrder.DoesNotExist(
                f"No secondary order found for {start_dt.year}-{start_dt.month:02d}. "
                "Ensure the service date falls within the booking range."
            )

    @staticmethod
    def cascade_status_change(
        primary_order: PrimaryOrder,
        new_status: str,
        specific_secondary_id: int = None,
        specific_ternary_id: int = None,
    ) -> None:
        secondary_ids = primary_order.secondary_orders.values_list("id", flat=True)

        if new_status == BookingStatus.CANCELLED and not specific_secondary_id and not specific_ternary_id:
            SecondaryOrder.objects.filter(id__in=secondary_ids).update(status=new_status, status_locked=True)
            TernaryOrder.objects.filter(secondary_order_id__in=secondary_ids).update(status=new_status, status_locked=True)
        elif specific_ternary_id:
            pass
        elif specific_secondary_id:
            TernaryOrder.objects.filter(
                secondary_order_id=specific_secondary_id
            ).update(status=new_status, status_locked=True)
        else:
            SecondaryOrder.objects.filter(id__in=secondary_ids).update(status=new_status, status_locked=True)
            TernaryOrder.objects.filter(secondary_order_id__in=secondary_ids).update(status=new_status, status_locked=True)


class MonthAvailabilityChecker:
    """Checks daily availability and existing bookings for a patient across a month."""

    def __init__(
        self,
        patient_id: int,
        month: int,
        year: int,
        exclude_order_id: Optional[int] = None,
    ):
        self.patient_id = patient_id
        self.month = month
        self.year = year
        self.exclude_order_id = exclude_order_id
        self.last_day = calendar.monthrange(year, month)[1]
        self.month_start = datetime(year, month, 1, 0, 0, 0)
        self.month_end = datetime(year, month, self.last_day, 23, 59, 59)

    def check(self) -> dict:
        qs = self._build_queryset()

        month_first = date(self.year, self.month, 1)
        month_last = date(self.year, self.month, self.last_day)
        date_bookings: dict[date, list[dict]] = {}

        for sec in qs:
            po = sec.primary_order
            sec_loc = resolve_order_location_info(sec, fallback_type=po.booking_type if po else None)
            ternary_orders = []
            for t in sec.ternary_orders.all():
                t_loc = resolve_order_location_info(t)
                ternary_orders.append({
                    "ternary_order_id": t.pk,
                    "order_id": t.order_id,
                    "start_datetime": t.start_datetime,
                    "end_datetime": t.end_datetime,
                    "status": t.status,
                    "service_name": t.service.name if t.service else "—",
                    "package_name": t.package.name if t.package else "—",
                    "venue_name": t.venue.name if t.venue else None,
                    "booking_type": t.booking_type,
                    "locality": t_loc["locality"],
                    "location": t_loc["location"],
                })

            booking = {
                "secondary_order_id": sec.pk,
                "order_id": sec.order_id,
                "start_datetime": sec.start_datetime,
                "end_datetime": sec.end_datetime,
                "status": sec.status,
                "service_name": sec.service.name if sec.service else None,
                "package_name": sec.package.name if sec.package else None,
                "primary_order_id": po.order_id,
                "booking_type": sec.booking_type,
                "locality": sec_loc["locality"],
                "location": sec_loc["location"],
                "ternary_orders": ternary_orders,
            }

            cursor = max(sec.start_datetime.date(), month_first)
            end = min(sec.end_datetime.date(), month_last)
            while cursor <= end:
                date_bookings.setdefault(cursor, []).append(booking)
                cursor += timedelta(days=1)

        today = timezone.now().date()
        calendar_rows = []
        past_days = 0
        occupied_days = 0

        for day in range(1, self.last_day + 1):
            d = date(self.year, self.month, day)
            is_past = d < today
            bookings = date_bookings.get(d, [])
            is_avail = not bookings

            if is_past:
                past_days += 1
            if not is_avail:
                occupied_days += 1

            calendar_rows.append({
                "date": d,
                "is_available": is_avail,
                "is_past": is_past,
                "bookings": bookings,
            })

        return {
            "patient_id": self.patient_id,
            "month": self.month,
            "year": self.year,
            "month_label": date(self.year, self.month, 1).strftime("%B %Y"),
            "total_days": self.last_day,
            "available_days": self.last_day - occupied_days,
            "occupied_days": occupied_days,
            "past_days": past_days,
            "calendar": calendar_rows,
        }

    def _build_queryset(self):
        active_ternaries = Prefetch(
            "ternary_orders",
            queryset=TernaryOrder.objects.exclude(status=BookingStatus.CANCELLED)
            .select_related("service", "venue", "venue__location", "package")
            .order_by("start_datetime"),
        )

        qs = (
            SecondaryOrder.objects.filter(
                primary_order__patient_id=self.patient_id,
                is_registration_fee=False,
                start_datetime__lt=self.month_end,
                end_datetime__gt=self.month_start,
            )
            .exclude(primary_order__status=BookingStatus.CANCELLED)
            .exclude(status=BookingStatus.CANCELLED)
            .select_related(
                "primary_order",
                "service",
                "package",
                "venue",
                "venue__location",
            )
            .prefetch_related(active_ternaries)
            .order_by("start_datetime")
        )

        if self.exclude_order_id:
            qs = qs.exclude(primary_order_id=self.exclude_order_id)

        return qs


class PaymentMappingService:
    AUTO_MAP_THRESHOLD = Decimal("90.00")
    REVIEW_THRESHOLD = Decimal("65.00")
    AMBIGUITY_MARGIN = Decimal("10.00")

    def __init__(self, payment):
        self.payment = payment

    def run(self, dry_run: bool = False):
        if self.payment.invoice_id:
            return {"status": "ALREADY_MAPPED", "payment_id": self.payment.id, "invoice_id": self.payment.invoice_id}

        candidates = self._find_candidates()
        scored = [r for r in (self._score_invoice(inv) for inv in candidates) if r["score"] > 0]
        scored.sort(key=lambda x: x["score"], reverse=True)

        if not scored:
            return {"status": "UNMAPPED", "payment_id": self.payment.id, "dry_run": True} if dry_run else self._mark_unmapped()

        best = scored[0]
        runner_up = scored[1] if len(scored) > 1 else None

        if best["score"] >= self.AUTO_MAP_THRESHOLD:
            if runner_up and (best["score"] - runner_up["score"]) < self.AMBIGUITY_MARGIN:
                return {"status": "REVIEW", "payment_id": self.payment.id, "dry_run": True} if dry_run else self._mark_review(best, scored)
            return {
                "status": "AUTO_MAPPED",
                "payment_id": self.payment.id,
                "invoice_id": best["invoice"].id,
                "confidence": float(best["score"]),
                "reason": best["reason"],
                "dry_run": True,
            } if dry_run else self._auto_map(best)

        if best["score"] >= self.REVIEW_THRESHOLD:
            return {"status": "REVIEW", "payment_id": self.payment.id, "dry_run": True} if dry_run else self._mark_review(best, scored)

        return {"status": "UNMAPPED", "payment_id": self.payment.id, "dry_run": True} if dry_run else self._mark_unmapped()

    def _find_candidates(self):
        return Invoice.objects.filter(
            status__in=["ISSUED", "PARTIALLY_PAID", "OVERDUE", "UNPAID"]
        ).select_related("patient", "user")

    def _score_invoice(self, invoice):
        score = Decimal("0.0")
        reason = {}

        if self._reference_contains_invoice(self.payment.reference, invoice.invoice_number):
            score += Decimal("80.0")
            reason["reference_invoice_match"] = True

        if invoice.patient and self._patient_from_reference(self.payment.reference, invoice.patient):
            score += Decimal("40.0")
            reason["patient_match"] = True

        if invoice.remaining_amount == self.payment.amount:
            score += Decimal("30.0")
            reason["amount_match"] = True
        elif invoice.remaining_amount >= self.payment.amount:
            score += Decimal("10.0")
            reason["amount_fits_remaining"] = True

        return {
            "invoice": invoice,
            "score": min(score, Decimal("100.0")),
            "reason": reason,
        }

    @transaction.atomic
    def _auto_map(self, result):
        payment = Payment.objects.select_for_update().select_related("invoice").get(pk=self.payment.pk)
        if payment.invoice_id:
            return {"status": "ALREADY_MAPPED", "payment_id": payment.id, "invoice_id": payment.invoice_id}

        invoice = Invoice.objects.select_for_update().get(pk=result["invoice"].pk)
        invoice.recalculate_payments()
        if invoice.remaining_amount < payment.amount:
            stale_candidate = {
                **result,
                "reason": {
                    **result["reason"],
                    "amount_fits_remaining": False,
                    "balance_changed_during_mapping": True,
                },
            }
            return self._mark_review(stale_candidate, [stale_candidate])

        patient = invoice.patient
        payment.invoice = invoice
        payment.patient = patient
        payment.mapping_status = "AUTO_MAPPED"
        payment.mapping_meta = {
            "source": self._get_source(result["reason"]),
            "confidence": float(result["score"]),
            "reason": result["reason"],
        }
        payment.save(update_fields=["invoice", "patient", "mapping_status", "mapping_meta", "updated_at"])
        invoice.recalculate_payments()

        return {
            "status": "AUTO_MAPPED",
            "payment_id": payment.id,
            "invoice_id": invoice.id,
            "patient_id": patient.id if patient else None,
            "confidence": float(result["score"]),
            "reason": result["reason"],
        }

    def _mark_review(self, best, candidates):
        mapping_reason = {
            "best_candidate": {
                "invoice_id": best["invoice"].id,
                "invoice_number": best["invoice"].invoice_number,
                "score": float(best["score"]),
                "reason": best["reason"],
            },
            "other_candidates": [
                {
                    "invoice_id": x["invoice"].id,
                    "invoice_number": x["invoice"].invoice_number,
                    "score": float(x["score"]),
                    "reason": x["reason"],
                }
                for x in candidates[1:5]
            ],
        }
        self.payment.mapping_status = "REVIEW"
        self.payment.mapping_meta = mapping_reason
        self.payment.save(update_fields=["mapping_status", "mapping_meta", "updated_at"])
        return {
            "status": "REVIEW",
            "payment_id": self.payment.id,
            "source": self._get_source(best["reason"]),
            "confidence": float(best["score"]),
            "reason": mapping_reason,
        }

    def _mark_unmapped(self):
        self.payment.mapping_status = "UNMAPPED"
        self.payment.save(update_fields=["mapping_status", "updated_at"])
        return {"status": "UNMAPPED", "payment_id": self.payment.id}

    @staticmethod
    def _normalize(value):
        if not value:
            return ""
        return re.sub(r"[^A-Z0-9]", "", str(value).upper())

    def _reference_contains_invoice(self, reference, invoice_number):
        ref = self._normalize(reference)
        inv = self._normalize(invoice_number)
        return bool(ref and inv and inv in ref)

    def _patient_from_reference(self, reference, patient):
        if not reference or not patient:
            return False
        normalized_reference = self._normalize(reference)
        if hasattr(patient, "patient_id") and patient.patient_id and self._normalize(patient.patient_id) in normalized_reference:
            return True
        if hasattr(patient, "phone") and patient.phone and patient.phone in normalized_reference:
            return True
        first = getattr(patient, "first_name", "") or ""
        last = getattr(patient, "last_name", "") or ""
        full_name = self._normalize(f"{first}{last}")
        if full_name and full_name in normalized_reference:
            return True
        return False

    @staticmethod
    def _get_source(reason):
        if reason.get("reference_invoice_match"):
            return "REFERENCE_INVOICE"
        if reason.get("patient_match") and reason.get("amount_match"):
            return "PATIENT_AMOUNT"
        if reason.get("amount_match"):
            return "AMOUNT_DATE"
        return "AUTO"
