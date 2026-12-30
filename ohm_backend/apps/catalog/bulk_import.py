"""Bulk Excel import and template generation for catalog resources and patient usage."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
import re

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from rest_framework.exceptions import PermissionDenied, ValidationError as DRFValidationError

from apps.billing.constants import (
    BookingEntity,
    InvoiceLineType,
    InvoiceStatus,
    InvoiceType,
    Uom,
)
from apps.billing.models import Invoice, InvoiceItem, Patient
from apps.billing.services import (
    _build_resource_item_description,
    _build_resource_item_specification,
    _compute_line_amounts,
    _resolve_invoice_supply_type,
    _resolve_resource_unit_price,
    get_or_create_patient_monthly_resource_invoice,
    recalculate_resource_invoice,
)

from .models import Resource, ResourceVariant, ResourceCategory

MAX_CATALOG_ROWS = 1000
MAX_USAGE_ROWS = 10000

_EXCEL_ERRORS = frozenset({
    "#N/A",
    "#VALUE!",
    "#REF!",
    "#DIV/0!",
    "#NUM!",
    "#NAME?",
    "#NULL!",
})

_UOM_ALIASES = {
    "PCS": Uom.PCS,
    "PC": Uom.PCS,
    "PIECE": Uom.PCS,
    "PIECES": Uom.PCS,
    "NOS": Uom.NOS,
    "NO": Uom.NOS,
    "UNIT": Uom.UNT,
    "UNITS": Uom.UNT,
    "UNT": Uom.UNT,
    "HOUR": Uom.HRS,
    "HOURS": Uom.HRS,
    "HR": Uom.HRS,
    "HRS": Uom.HRS,
    "DAY": Uom.DAY,
    "DAYS": Uom.DAY,
    "MONTH": Uom.MTH,
    "MTH": Uom.MTH,
    "YEAR": Uom.YR,
    "YR": Uom.YR,
    "ROLL": Uom.ROL,
    "ROL": Uom.ROL,
    "BOX": Uom.BOX,
    "PACK": Uom.PAC,
    "PAC": Uom.PAC,
    "PACKET": Uom.PKT,
    "PKT": Uom.PKT,
    "BOTTLE": Uom.BTL,
    "BTL": Uom.BTL,
    "LITRE": Uom.LTR,
    "LITER": Uom.LTR,
    "LTR": Uom.LTR,
    "ML": Uom.ML,
    "KG": Uom.KGS,
    "KGS": Uom.KGS,
    "GM": Uom.GMS,
    "GMS": Uom.GMS,
    "SET": Uom.SET,
    "PAIR": Uom.PR,
    "PR": Uom.PR,
    "DOZEN": Uom.DOZ,
    "DOZ": Uom.DOZ,
    "BAG": Uom.BAG,
    "CAN": Uom.CAN,
    "VISIT": Uom.VST,
    "VISITS": Uom.VST,
    "VST": Uom.VST,
    "OTHER": Uom.OTH,
    "OTH": Uom.OTH,
}

_CONSUMABLE_MASTER_ALIASES = {
    "name": ("list of consumables", "consumable", "resource", "resource name", "item name"),
    "invoice_flag": ("invoice / non invoicable", "invoice / non-invoicable", "invoicable", "billable"),
    "quantity": ("quantity", "qty"),
    "uom": ("uom", "unit"),
    "base_price": ("invoice base value", "base price", "base value", "unit price", "price"),
    "tax": ("tax", "gst", "gst rate"),
    "total_value": ("invoice total value", "invoice value", "total value"),
    "mrp": ("mrp", "compare at price"),
}

_INVENTORY_ALIASES = {
    "name": ("list of consumables", "consumable", "resource", "resource name", "item name"),
    "opening": ("inventory as of", "opening inventory", "opening stock"),
    "incoming": ("incoming inventory", "incoming", "total quantity", "stock in"),
    "consumption": ("consumption", "consumed"),
    "net": ("net inventory", "available inventory", "available quantity", "net stock"),
}

_RAW_USAGE_ALIASES = {
    "date": ("date", "usage date", "billing date"),
    "patient_id": ("patient id", "patient_id"),
    "patient_name": ("patient name", "customer name", "patient"),
    "consumable": ("consumable", "list of consumables", "resource", "resource name", "item"),
    "quantity": ("quantity", "qty"),
    "uom": ("uom", "unit"),
    "mrp": ("mrp",),
    "base_price": ("base price", "invoice base value", "unit price", "price"),
    "tax": ("tax", "gst", "gst rate"),
    "invoice_value": ("invoice value", "invoice total value", "total value"),
}


def _norm_text(val) -> str:
    if val is None:
        return ""
    text = " ".join(str(val).strip().split())
    if text.upper() in _EXCEL_ERRORS:
        return ""
    return text


def _norm_header(val) -> str:
    return _norm_text(val).lower()


def _parse_decimal(val, *, quantize_2: bool = True) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float, Decimal)):
        try:
            d = Decimal(str(val))
        except InvalidOperation:
            return None
    else:
        raw = _norm_text(val)
        if not raw or raw in {"-", "--", "N/A", "NA"}:
            return None
        raw = raw.replace(",", "").rstrip("%").strip()
        try:
            d = Decimal(raw)
        except InvalidOperation:
            return None
    if quantize_2:
        return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return d


def _parse_tax_percent(val, default: Decimal = Decimal("0.00")) -> Decimal:
    raw = _norm_text(val)
    is_percent_str = isinstance(val, str) and "%" in raw
    parsed = _parse_decimal(val, quantize_2=False)
    if parsed is None or parsed < 0:
        return default
    if not is_percent_str and Decimal("0") < parsed < Decimal("1"):
        parsed = parsed * Decimal("100")
    return parsed.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _parse_int(val, default: int | None = 0) -> int | None:
    parsed = _parse_decimal(val, quantize_2=False)
    if parsed is None:
        return default
    return int(parsed.to_integral_value(rounding=ROUND_HALF_UP))


def _parse_date(val) -> date | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    raw = _norm_text(val)
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d-%b-%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _normalize_uom(val, default: str = Uom.PCS) -> str:
    raw = _norm_text(val).upper()
    if not raw:
        return default
    if raw in _UOM_ALIASES:
        return _UOM_ALIASES[raw]
    if raw in set(Uom.values):
        return raw
    return Uom.OTH


def _find_sheet(workbook, *candidate_names: str):
    by_lower = {_norm_header(name): workbook[name] for name in workbook.sheetnames}
    for candidate in candidate_names:
        ws = by_lower.get(_norm_header(candidate))
        if ws is not None:
            return ws
    return None


def _find_header_row(sheet, alias_map: dict[str, tuple[str, ...]], required_keys: tuple[str, ...], max_scan_rows: int = 5):
    """Scan top rows of a worksheet to locate headers (supports blank leading columns)."""
    best = None
    for row_idx, row in enumerate(sheet.iter_rows(min_row=1, max_row=max_scan_rows, values_only=True), start=1):
        col_map: dict[str, int] = {}
        for col_idx, cell in enumerate(row):
            header = _norm_header(cell)
            if not header:
                continue
            for field, aliases in alias_map.items():
                if field not in col_map and header in aliases:
                    col_map[field] = col_idx
                    break
        if all(req in col_map for req in required_keys):
            return row_idx, col_map
        if col_map and (best is None or len(col_map) > len(best[1])):
            best = (row_idx, col_map)
    return None, (best[1] if best else {})


def _cell(row: tuple, col_map: dict[str, int], key: str):
    idx = col_map.get(key)
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _extract_master_consumables(sheet) -> tuple[dict[str, dict], list[dict]]:
    entries: dict[str, dict] = {}
    failed: list[dict] = []
    if sheet is None:
        return entries, failed

    header_row, col_map = _find_header_row(
        sheet,
        _CONSUMABLE_MASTER_ALIASES,
        required_keys=("name",),
    )
    if header_row is None:
        raise DRFValidationError({
            "file": f"Sheet '{sheet.title}' must contain a 'List of Consumables' header column."
        })

    for row_num, row in enumerate(
        sheet.iter_rows(min_row=header_row + 1, values_only=True),
        start=header_row + 1,
    ):
        if row_num > MAX_CATALOG_ROWS + header_row:
            raise DRFValidationError({
                "file": f"Sheet '{sheet.title}' exceeds maximum supported limit of {MAX_CATALOG_ROWS} rows."
            })
        name = _norm_text(_cell(row, col_map, "name"))
        if not name:
            continue

        inv_flag = _norm_text(_cell(row, col_map, "invoice_flag")).lower()
        is_invoicable = "non" not in inv_flag if inv_flag else True
        uom = _normalize_uom(_cell(row, col_map, "uom"), default=Uom.PCS)
        base_price = _parse_decimal(_cell(row, col_map, "base_price"))
        mrp = _parse_decimal(_cell(row, col_map, "mrp"))
        tax_percent = _parse_tax_percent(_cell(row, col_map, "tax"), default=Decimal("0.00"))

        if base_price is not None and base_price < 0:
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "name": name,
                "error": "Invoice base value cannot be negative.",
            })
            continue
        if mrp is not None and mrp < 0:
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "name": name,
                "error": "MRP cannot be negative.",
            })
            continue

        entries[name.lower()] = {
            "row": row_num,
            "sheet": sheet.title,
            "name": name[:200],
            "is_invoicable": is_invoicable,
            "uom": uom,
            "price": base_price if base_price is not None else Decimal("0.00"),
            "has_price": True,
            "compare_at_price": mrp,
            "tax_percent": tax_percent,
            "total_quantity": None,
            "available_quantity": None,
        }
    return entries, failed


def _merge_inventory_sheet(sheet, entries: dict[str, dict]) -> None:
    if sheet is None:
        return
    header_row, col_map = _find_header_row(
        sheet,
        _INVENTORY_ALIASES,
        required_keys=("name",),
    )
    if header_row is None:
        raise DRFValidationError({
            "file": f"Sheet '{sheet.title}' must contain a 'List of Consumables' header column."
        })

    for row_num, row in enumerate(
        sheet.iter_rows(min_row=header_row + 1, values_only=True),
        start=header_row + 1,
    ):
        if row_num > MAX_CATALOG_ROWS + header_row:
            raise DRFValidationError({
                "file": f"Sheet '{sheet.title}' exceeds maximum supported limit of {MAX_CATALOG_ROWS} rows."
            })
        name = _norm_text(_cell(row, col_map, "name"))
        if not name:
            continue

        opening = _parse_int(_cell(row, col_map, "opening"), default=0) or 0
        incoming = _parse_int(_cell(row, col_map, "incoming"), default=0) or 0
        net = _parse_int(_cell(row, col_map, "net"), default=None)

        total_qty = max(0, opening + incoming)
        if net is not None:
            avail_qty = max(0, net)
            if total_qty == 0 and avail_qty > 0:
                total_qty = avail_qty
            avail_qty = min(avail_qty, total_qty)
        else:
            avail_qty = total_qty

        key = name.lower()
        if key not in entries:
            entries[key] = {
                "row": row_num,
                "sheet": sheet.title,
                "name": name[:200],
                "is_invoicable": True,
                "uom": Uom.PCS,
                "price": Decimal("0.00"),
                "has_price": False,
                "compare_at_price": None,
                "tax_percent": Decimal("0.00"),
                "total_quantity": total_qty,
                "available_quantity": avail_qty,
            }
        else:
            entries[key]["total_quantity"] = total_qty
            entries[key]["available_quantity"] = avail_qty


def _upsert_catalog_resources(
    entries: dict[str, dict],
    *,
    default_category: str,
    venue=None,
    service=None,
) -> tuple[dict[str, Resource], dict]:
    existing_by_lower = {
        r.name.strip().lower(): r
        for r in Resource.objects.prefetch_related("variants").filter(is_deleted=False)
    }
    created: list[dict] = []
    updated: list[dict] = []

    for key, data in entries.items():
        total_qty = data["total_quantity"]
        avail_qty = data["available_quantity"]
        invoicable_tag = "invoicable" if data["is_invoicable"] else "non_invoicable"

        resource = existing_by_lower.get(key)
        is_new = resource is None

        if is_new:
            t_qty = total_qty if total_qty is not None else 0
            a_qty = avail_qty if avail_qty is not None else t_qty
            resource = Resource.objects.create(
                name=data["name"], category=default_category,
                tags=["consumable", invoicable_tag], venue=venue, service=service, is_active=True,
            )
            existing_by_lower[key] = resource
        else:
            update_fields: list[str] = []
            if not resource.category and default_category:
                resource.category = default_category
                update_fields.append("category")
            if venue is not None and resource.venue_id is None:
                resource.venue = venue
                update_fields.append("venue")
            if service is not None and resource.service_id is None:
                resource.service = service
                update_fields.append("service")

            existing_tags = list(resource.tags or [])
            desired_tags = existing_tags[:]
            for tag in ("consumable", invoicable_tag):
                if tag not in desired_tags:
                    desired_tags.append(tag)
            opposite = "non_invoicable" if invoicable_tag == "invoicable" else "invoicable"
            if opposite in desired_tags:
                desired_tags.remove(opposite)
            if desired_tags != existing_tags:
                resource.tags = desired_tags
                update_fields.append("tags")

            if update_fields:
                resource.save(update_fields=[*update_fields, "updated_at"])

        if resource.category and not resource.category_ref_id:
            category, _ = ResourceCategory.objects.get_or_create(name=resource.category)
            resource.category_ref = category
            resource.save(update_fields=["category_ref", "updated_at"])

        from .models import VenueStock
        stock_venue = venue if venue is not None else resource.venue
        if total_qty is not None or avail_qty is not None or is_new:
            stock, created_stock = VenueStock.objects.select_for_update().get_or_create(
                resource=resource, venue=stock_venue, variant=None, storage_location="",
            )
            old_available = stock.available_quantity
            physical = total_qty if total_qty is not None else stock.physical_quantity
            available = avail_qty if avail_qty is not None else (physical if created_stock else min(old_available, physical))
            if available > physical:
                raise ValueError(f"Available quantity exceeds total for {resource.name}.")
            stock.physical_quantity = physical
            stock.allocated_quantity = physical - available
            stock.save()

        default_variant = resource.variants.filter(option_values={}).order_by("id").first()
        if default_variant is None:
            default_variant = ResourceVariant.objects.create(
                resource=resource,
                option_values={},
                name=resource.name,
                price=data["price"],
                compare_at_price=data["compare_at_price"],
                is_active=True,
            )
        else:
            v_fields = []
            if data.get("has_price", True) and default_variant.price != data["price"]:
                default_variant.price = data["price"]
                v_fields.append("price")
            if data["compare_at_price"] is not None and default_variant.compare_at_price != data["compare_at_price"]:
                default_variant.compare_at_price = data["compare_at_price"]
                v_fields.append("compare_at_price")
            if not default_variant.is_active:
                default_variant.is_active = True
                v_fields.append("is_active")
            if v_fields:
                default_variant.save(update_fields=v_fields)

        record_summary = {
            "row": data["row"],
            "sheet": data["sheet"],
            "id": resource.pk,
            "name": resource.name,
            "uom": data["uom"],
            "price": f"{default_variant.price:.2f}",
            "compare_at_price": (
                f"{default_variant.compare_at_price:.2f}"
                if default_variant.compare_at_price is not None
                else None
            ),
            "tax_percent": f"{data['tax_percent']:.2f}",
            "total_quantity": resource.total_quantity,
            "available_quantity": resource.available_quantity,
        }
        if is_new:
            created.append(record_summary)
        else:
            updated.append(record_summary)

    return existing_by_lower, {"created": created, "updated": updated}


def _build_patient_lookup() -> tuple[dict[str, Patient], dict[str, Patient | None], dict[str, Patient | None]]:
    """Build exact patient_id, stripped numeric patient_id, and unambiguous full-name indices."""
    by_exact_pid: dict[str, Patient] = {}
    by_stripped_pid: dict[str, Patient | None] = {}
    by_name: dict[str, Patient | None] = {}

    for patient in Patient.objects.filter(is_deleted=False):
        pid = (patient.patient_id or "").strip()
        if pid:
            by_exact_pid[pid.lower()] = patient
            if pid.isdigit():
                stripped = pid.lstrip("0") or "0"
                if stripped in by_stripped_pid and by_stripped_pid[stripped].pk != patient.pk:
                    by_stripped_pid[stripped] = None  # Ambiguous
                elif stripped not in by_stripped_pid:
                    by_stripped_pid[stripped] = patient

        full_name = " ".join(
            part for part in (patient.first_name.strip(), "" if patient.last_name.strip() == "-" else patient.last_name.strip()) if part
        ).lower()
        if full_name:
            if full_name in by_name and by_name[full_name] is not None and by_name[full_name].pk != patient.pk:
                by_name[full_name] = None  # Ambiguous
            elif full_name not in by_name:
                by_name[full_name] = patient

    return by_exact_pid, by_stripped_pid, by_name


def _resolve_patient(raw_pid: str, raw_name: str, by_exact_pid, by_stripped_pid, by_name) -> tuple[Patient | None, str]:
    if raw_pid:
        patient = by_exact_pid.get(raw_pid.lower())
        if patient is not None:
            return patient, ""
        if raw_pid.isdigit():
            stripped = raw_pid.lstrip("0") or "0"
            candidate = by_stripped_pid.get(stripped)
            if candidate is not None:
                return candidate, ""
            if stripped in by_stripped_pid:
                return None, f"Patient ID '{raw_pid}' matches multiple patients."
        return None, f"Patient with patient_id '{raw_pid}' not found."

    if not raw_name:
        return None, "Patient ID or Patient Name is required."
    normalized_name = re.sub(r"\s+", " ", raw_name.strip()).lower()
    if normalized_name not in by_name:
        return None, f"Patient ID is missing and patient '{raw_name}' was not found."
    patient = by_name[normalized_name]
    if patient is None:
        return None, f"Patient ID is missing and patient name '{raw_name}' is ambiguous."
    return patient, ""


def _existing_usage_key_counts() -> Counter:
    existing_items = (
        InvoiceItem.objects.select_related("invoice")
        .filter(
            line_type=InvoiceLineType.RESOURCE,
            invoice__invoice_type_tag=InvoiceType.RESOURCE,
            invoice__booking_entity=BookingEntity.RESOURCE,
            invoice__secondary_order__isnull=True,
            invoice__ternary_order__isnull=True,
            invoice__patient__isnull=False,
            resource__isnull=False,
            date__isnull=False,
        )
        .exclude(invoice__status__in=[InvoiceStatus.VOID, InvoiceStatus.CANCELLED])
        .values_list("invoice__patient_id", "date", "resource_id", "quantity")
    )
    counts: Counter = Counter()
    for pat_id, item_date, res_id, qty in existing_items:
        key = (
            pat_id,
            item_date,
            res_id,
            Decimal(str(qty)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        )
        counts[key] += 1
    return counts


def _import_usage_rows(
    sheet,
    *,
    master_entries: dict[str, dict],
    resources_by_lower: dict[str, Resource],
) -> dict:
    header_row, col_map = _find_header_row(
        sheet,
        _RAW_USAGE_ALIASES,
        required_keys=("date", "consumable", "quantity"),
    )
    if header_row is None:
        raise DRFValidationError({
            "file": f"Sheet '{sheet.title}' must contain Date, Consumable, and Quantity columns."
        })

    by_exact_pid, by_stripped_pid, by_name = _build_patient_lookup()
    existing_counts = _existing_usage_key_counts()

    created_count = 0
    skipped: list[dict] = []
    failed: list[dict] = []
    invoice_cache: dict[tuple[int, int, int], tuple[Invoice, str, int]] = {}
    pending_items: list[InvoiceItem] = []

    for row_num, row in enumerate(
        sheet.iter_rows(min_row=header_row + 1, values_only=True),
        start=header_row + 1,
    ):
        if row_num > MAX_USAGE_ROWS + header_row:
            raise DRFValidationError({
                "file": f"Sheet '{sheet.title}' exceeds maximum supported limit of {MAX_USAGE_ROWS} rows."
            })

        raw_pid = _norm_text(_cell(row, col_map, "patient_id"))
        raw_pname = _norm_text(_cell(row, col_map, "patient_name"))
        raw_consumable = _norm_text(_cell(row, col_map, "consumable"))
        raw_qty = _cell(row, col_map, "quantity")
        qty = _parse_decimal(raw_qty)

        # Skip blank template rows (for example pre-filled dates with no patient, consumable, or quantity)
        if not raw_pid and not raw_pname and not raw_consumable and qty is None:
            continue

        row_date = _parse_date(_cell(row, col_map, "date"))
        if row_date is None:
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid,
                "consumable": raw_consumable,
                "error": "Valid Date is required.",
            })
            continue

        patient, pat_err = _resolve_patient(raw_pid, raw_pname, by_exact_pid, by_stripped_pid, by_name)
        if patient is None:
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid,
                "patient_name": raw_pname,
                "consumable": raw_consumable,
                "error": pat_err,
            })
            continue

        if not raw_consumable:
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid or patient.patient_id,
                "error": "Consumable is required.",
            })
            continue

        resource = resources_by_lower.get(raw_consumable.lower())
        if resource is None:
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid or patient.patient_id,
                "consumable": raw_consumable,
                "error": f"Consumable '{raw_consumable}' not found in catalog.",
            })
            continue

        if qty is None:
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid or patient.patient_id,
                "consumable": raw_consumable,
                "error": "Valid numeric Quantity is required.",
            })
            continue

        if qty == Decimal("0.00"):
            skipped.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid or patient.patient_id,
                "consumable": raw_consumable,
                "reason": "zero quantity",
            })
            continue

        if qty < Decimal("0.00"):
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid or patient.patient_id,
                "consumable": raw_consumable,
                "error": "Quantity cannot be negative.",
            })
            continue

        master_info = master_entries.get(raw_consumable.lower(), {})
        raw_uom = _norm_text(_cell(row, col_map, "uom"))
        uom = _normalize_uom(raw_uom, default=master_info.get("uom", Uom.PCS)) if raw_uom else master_info.get("uom", Uom.PCS)

        base_price = _parse_decimal(_cell(row, col_map, "base_price"))
        if base_price is None:
            base_price = master_info.get("price")
        if base_price is None:
            base_price = _resolve_resource_unit_price(resource, None, uom)
        if base_price < Decimal("0.00"):
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid or patient.patient_id,
                "consumable": raw_consumable,
                "error": "Base Price cannot be negative.",
            })
            continue

        raw_tax = _cell(row, col_map, "tax")
        if _norm_text(raw_tax):
            gst_rate = _parse_tax_percent(raw_tax, default=master_info.get("tax_percent", Decimal("0.00")))
        else:
            gst_rate = master_info.get("tax_percent", Decimal("0.00"))

        dup_key = (patient.pk, row_date, resource.pk, qty)
        if existing_counts[dup_key] > 0:
            existing_counts[dup_key] -= 1
            skipped.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid or patient.patient_id,
                "date": row_date.isoformat(),
                "consumable": raw_consumable,
                "reason": "duplicate",
            })
            continue

        try:
            period_key = (patient.pk, row_date.year, row_date.month)
            cached = invoice_cache.get(period_key)
            if cached is None:
                invoice = get_or_create_patient_monthly_resource_invoice(patient, row_date)
                supply_type = _resolve_invoice_supply_type(invoice)
                next_pos = (invoice.items.aggregate(max_pos=Max("position"))["max_pos"] or 0) + 1
            else:
                invoice, supply_type, next_pos = cached

            computed = _compute_line_amounts(
                quantity=qty,
                unit_price=base_price,
                discount_percent=Decimal("0.00"),
                gst_rate=gst_rate,
                supply_type=supply_type,
            )
            pending_items.append(
                InvoiceItem(
                    invoice=invoice,
                    position=next_pos,
                    line_type=InvoiceLineType.RESOURCE,
                    resource=resource,
                    resource_variant=None,
                    date=row_date,
                    description=_build_resource_item_description(resource, None),
                    hsn_sac="",
                    specification=_build_resource_item_specification(None),
                    quantity=qty,
                    uom=uom,
                    unit_price=base_price,
                    discount_percent=Decimal("0.00"),
                    lead_time="",
                    gst_rate=gst_rate,
                    **computed,
                )
            )
            invoice_cache[period_key] = (invoice, supply_type, next_pos + 1)
            created_count += 1
        except Exception as exc:
            failed.append({
                "sheet": sheet.title,
                "row": row_num,
                "patient_id": raw_pid or patient.patient_id,
                "consumable": raw_consumable,
                "error": str(exc),
            })

    if pending_items:
        InvoiceItem.objects.bulk_create(pending_items, batch_size=500)

    invoices_affected = []
    if invoice_cache:
        for inv, _, _ in sorted(invoice_cache.values(), key=lambda entry: entry[0].pk):
            recalculate_resource_invoice(inv)
            invoices_affected.append({
                "id": inv.pk,
                "invoice_number": inv.invoice_number,
                "patient": inv.patient_id,
                "patient_id": inv.patient.patient_id if inv.patient else "",
                "patient_name": inv.patient.get_full_name() if inv.patient else "",
                "period_start": inv.period_start.date().isoformat() if inv.period_start else None,
                "period_end": inv.period_end.date().isoformat() if inv.period_end else None,
                "total_amount": f"{inv.total_amount:.2f}",
            })

    return {
        "created_count": created_count,
        "skipped_count": len(skipped),
        "failed_count": len(failed),
        "skipped": skipped,
        "failed": failed,
        "invoices_affected": invoices_affected,
    }


def import_resource_workbook(
    file_obj,
    *,
    user,
    default_category: str = "Consumables",
    venue=None,
    service=None,
    import_usage: bool = True,
    dry_run: bool = False,
) -> dict:
    """Import catalog resources, inventory, and daily patient consumption from an Excel workbook."""
    try:
        workbook = load_workbook(file_obj, read_only=True, data_only=True)
    except Exception as exc:
        raise DRFValidationError({"file": f"Could not read workbook: {exc}"})

    try:
        master_ws = _find_sheet(workbook, "Invoicable consumable master", "Consumable Master", "Resources")
        inventory_ws = _find_sheet(workbook, "Inventory")
        usage_ws = _find_sheet(workbook, "Invoice Raw Data", "Usage Raw Data") if import_usage else None

        if master_ws is None and inventory_ws is None and usage_ws is None:
            raise DRFValidationError({
                "file": (
                    "Workbook must contain at least one recognized sheet: "
                    "'Invoicable consumable master', 'Inventory', or 'Invoice Raw Data'."
                )
            })

        if usage_ws is not None and not user.has_perm("billing.add_invoiceitem"):
            raise PermissionDenied(
                "You do not have permission to import patient resource consumption ('Invoice Raw Data')."
            )

        master_entries, master_failed = _extract_master_consumables(master_ws)
        _merge_inventory_sheet(inventory_ws, master_entries)

        with transaction.atomic():
            resources_by_lower, catalog_results = _upsert_catalog_resources(
                master_entries,
                default_category=default_category or "Consumables",
                venue=venue,
                service=service,
            )

            if usage_ws is not None:
                usage_results = _import_usage_rows(
                    usage_ws,
                    master_entries=master_entries,
                    resources_by_lower=resources_by_lower,
                )
            else:
                usage_results = {
                    "created_count": 0,
                    "skipped_count": 0,
                    "failed_count": 0,
                    "skipped": [],
                    "failed": [],
                    "invoices_affected": [],
                }

            if dry_run:
                transaction.set_rollback(True)

        resources_payload = {
            "created": catalog_results["created"],
            "updated": catalog_results["updated"],
            "failed": master_failed,
            "summary": {
                "created": len(catalog_results["created"]),
                "updated": len(catalog_results["updated"]),
                "failed": len(master_failed),
            },
        }

        return {
            "dry_run": dry_run,
            "resources": resources_payload,
            "usage": usage_results,
            "summary": {
                "resources_created": len(catalog_results["created"]),
                "resources_updated": len(catalog_results["updated"]),
                "resources_failed": len(master_failed),
                "usage_created": usage_results["created_count"],
                "usage_skipped": usage_results["skipped_count"],
                "usage_failed": usage_results["failed_count"],
                "invoices_affected": len(usage_results["invoices_affected"]),
            },
        }
    finally:
        workbook.close()


def build_resource_import_template() -> bytes:
    """Build an .xlsx template matching the VMC consumable master & daily updates structure."""
    wb = Workbook()

    ws_master = wb.active
    ws_master.title = "Invoicable consumable master"
    ws_master.append([
        "List of Consumables",
        "Invoice / Non invoicable",
        "Quantity",
        "UOM",
        "Markup",
        "Invoice base value",
        "Tax",
        "Invoice total value",
        "MRP",
        "Cost of Goods",
        "Tax Input",
        "Total cost of goods",
    ])
    ws_master.append([
        "Diaper Svaach Basic Sticker L",
        "Invoice",
        1,
        "PCS",
        1.2774,
        52.38,
        0.05,
        55.00,
        55.00,
        23.00,
        0.05,
        24.15,
    ])

    ws_inv = wb.create_sheet("Inventory")
    ws_inv.append([
        "List of Consumables",
        "Inventory as of ",
        "Incoming Inventory",
        "Consumption ",
        "Net Inventory",
    ])
    ws_inv.append([
        "Diaper Svaach Basic Sticker L",
        0,
        350,
        2,
        348,
    ])

    ws_cust = wb.create_sheet("Customer Master")
    ws_cust.append(["Patient ID", "Patient Name"])
    ws_cust.append(["00043", "Shanthamma"])

    ws_raw = wb.create_sheet("Invoice Raw Data")
    ws_raw.append([
        "Date",
        "Patient ID",
        "Patient Name",
        "Consumable",
        "Quantity",
        "UOM",
        "MRP",
        "Base Price",
        "Tax",
        "Invoice Value",
    ])
    today_iso = timezone.localdate().isoformat()
    ws_raw.append([
        today_iso,
        "00043",
        "Shanthamma",
        "Diaper Svaach Basic Sticker L",
        2,
        "PCS",
        55,
        52.38,
        0.05,
        55.00,
    ])

    buf = BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()
