"""
apps/billing/services.py
─────────────────────────
Business logic for quotes, invoices, GST calculations, and email delivery.
"""

from __future__ import annotations

import calendar
import logging
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from secrets import token_urlsafe

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db import connection, transaction
from django.db.models import Max
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import format_html_join
from django_tenants.utils import get_public_schema_name

from apps.platform import gst
from .constants import (
    BookingEntity,
    InvoiceLineType,
    InvoiceStatus,
    InvoiceType,
    PaymentMethod,
    PAYMENT_METHOD_NORMALIZE,
    QuoteLineKind,
    QuoteStatus,
    QuoteSupplyType,
    Uom,
)
from .models import (
    DocumentSequence,
    Invoice,
    InvoiceItem,
    InvoiceSequence,
    Patient,
    Payment,
    Quote,
    QuoteCounter,
    QuoteEvent,
    QuoteLine,
    QuoteTaxSettings,
)

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
MAX_LINES = 50


class BillingError(Exception):
    pass


def _money(value) -> Decimal:
    if value is None:
        return ZERO
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def default_issuer() -> dict:
    return getattr(
        settings,
        "INVOICE_DEFAULT_ISSUER",
        {
            "logo": "",
            "company_name": "Healthcare & Wellness Services",
            "company_address": "India",
            "company_phone": "",
            "gstin": "",
            "state": "Karnataka",
            "contact_name": "Billing Dept",
            "contact_phone": "",
            "contact_email": getattr(settings, "DEFAULT_FROM_EMAIL", "billing@example.com"),
        },
    )


def default_terms() -> str:
    return getattr(
        settings,
        "INVOICE_DEFAULT_TERMS",
        "1. Payment due as agreed on invoice issue date.\n"
        "2. Service delivery subject to availability.\n"
        "3. Applicable taxes charged per government regulations.\n"
        "4. Subject to local jurisdiction.",
    )


def default_due_days() -> int:
    return getattr(settings, "INVOICE_DEFAULT_DUE_DAYS", 15)


def get_seller_tax_settings() -> tuple[str, str, str]:
    """Return (state_code, state_name, gstin) from QuoteTaxSettings or settings."""
    tax_cfg = QuoteTaxSettings.objects.first()
    if tax_cfg and tax_cfg.state_code:
        return tax_cfg.state_code, tax_cfg.state_name, tax_cfg.gstin
    issuer = default_issuer()
    state_name = issuer.get("state", "Karnataka")
    state_code = gst.resolve_state_code(issuer.get("gstin", ""), state_name) or "29"
    return state_code, state_name, issuer.get("gstin", "")


def next_invoice_number(issue_date=None, *, lock: bool = True) -> str:
    """Gap-free invoice numbering per year (e.g. 101/2026)."""
    issue_date = issue_date or timezone.localdate()
    year = issue_date.year
    with transaction.atomic():
        if lock:
            seq, _ = InvoiceSequence.objects.select_for_update().get_or_create(year=year)
            seq.last_number += 1
            seq.save(update_fields=["last_number"])
            number = seq.last_number
        else:
            seq = InvoiceSequence.objects.filter(year=year).first()
            number = (seq.last_number + 1) if seq else 1
    return f"{number:04d}/{year}"


def next_quote_number(period=None) -> str:
    """Generate the next quote number in Q-YYMM-XXXX format."""
    period = period or timezone.localdate().strftime("%y%m")
    with transaction.atomic():
        counter, _ = QuoteCounter.objects.select_for_update().get_or_create(period=period)
        counter.last_seq += 1
        counter.save(update_fields=["last_seq"])
        seq_num = counter.last_seq
    return f"Q-{period}-{seq_num:04d}"


# ---------------------------------------------------------------------------
# Quote Calculations and Actions
# ---------------------------------------------------------------------------

def recalculate_quote(quote: Quote) -> Quote:
    """Recalculate GST line items and totals for a Quote."""
    seller_code, seller_name, seller_gstin = get_seller_tax_settings()
    quote.seller_state_code = seller_code
    quote.seller_state_name = seller_name
    quote.seller_gstin = seller_gstin

    buyer_code = gst.resolve_state_code(quote.gstin, quote.state)
    quote.state_code = buyer_code or ""
    quote.place_of_supply_code = buyer_code or seller_code

    stype, _ = gst.determine_supply_type(seller_code, quote.place_of_supply_code)
    quote.supply_type = stype

    lines = list(quote.lines.all())
    subtotal = ZERO
    discount_total = ZERO
    taxable_sum = ZERO
    cgst_sum = ZERO
    sgst_sum = ZERO
    igst_sum = ZERO

    for line in lines:
        qty = Decimal(str(line.qty or 1))
        unit_price = Decimal(str(line.unit_price or 0)) if line.unit_price is not None else ZERO
        disc_pct = Decimal(str(line.discount_percent or 0))
        gst_rate = Decimal(str(line.gst_rate or 0))

        gross = _money(qty * unit_price)
        disc_amt = _money(gross * (disc_pct / Decimal("100")))
        taxable = max(gross - disc_amt, ZERO)

        subtotal += gross
        discount_total += disc_amt
        taxable_sum += taxable

        tax_breakdown = gst.compute_tax(taxable, gst_rate, stype)
        line.taxable_value = taxable
        line.cgst_amount = tax_breakdown["cgst"]
        line.sgst_amount = tax_breakdown["sgst"]
        line.igst_amount = tax_breakdown["igst"]
        line.line_total = taxable + line.cgst_amount + line.sgst_amount + line.igst_amount
        line.save()

        cgst_sum += line.cgst_amount
        sgst_sum += line.sgst_amount
        igst_sum += line.igst_amount

    # Charges
    freight = Decimal(str(quote.freight or 0))
    packing = Decimal(str(quote.packing or 0))
    charges = freight + packing
    charges_gst_rate = Decimal(str(quote.charges_gst_rate or 18))
    charges_tax = gst.compute_tax(charges, charges_gst_rate, stype)

    quote.subtotal = subtotal
    quote.discount_total = discount_total
    quote.taxable_amount = taxable_sum + charges
    quote.cgst = cgst_sum + charges_tax["cgst"]
    quote.sgst = sgst_sum + charges_tax["sgst"]
    quote.igst = igst_sum + charges_tax["igst"]

    raw_total = quote.taxable_amount + quote.cgst + quote.sgst + quote.igst
    rounded = raw_total.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    quote.round_off = rounded - raw_total
    quote.total = rounded
    quote.save()
    return quote


@transaction.atomic
def create_quote(
    *,
    company: str,
    buyer_email: str,
    state: str,
    lines: list[dict],
    user=None,
    patient=None,
    venue=None,
    service=None,
    resource=None,
    booking_entity=None,
    **kwargs,
) -> Quote:
    """Create a new Draft Quote with its lines and initial event."""
    number = kwargs.pop("number", None) or next_quote_number()
    quote = Quote.objects.create(
        number=number,
        company=company,
        buyer_email=buyer_email,
        state=state,
        patient=patient,
        venue=venue,
        service=service,
        resource=resource,
        booking_entity=booking_entity,
        created_by=user,
        created_by_email=user.email if user else "",
        **kwargs,
    )
    for idx, item in enumerate(lines, start=1):
        QuoteLine.objects.create(quote=quote, position=idx, **item)
    recalculate_quote(quote)
    QuoteEvent.objects.create(
        quote=quote,
        kind="created",
        actor=user,
        detail=f"Quote created with {len(lines)} line(s)",
    )
    return quote


@transaction.atomic
def send_quote(quote: Quote, user=None, *, test_recipients=None, response_url=None) -> Quote:
    """Send a Quote to the buyer by email."""
    quote = Quote.objects.select_for_update().get(pk=quote.pk)
    if quote.status != QuoteStatus.DRAFT:
        raise ValueError("Only draft quotes can be sent.")
    recalculate_quote(quote)

    recipients = test_recipients or [quote.buyer_email]
    subject = f"{'[TEST] ' if test_recipients else ''}Quote {quote.number} R{quote.revision}"
    money_fmt = lambda v: f"₹{v:,.2f}"

    item_rows = [
        {
            "serial": l.position,
            "name": l.item,
            "description": l.specification or "",
            "hsn_sac": l.hsn_sac or "—",
            "uom": l.get_uom_display(),
            "qty": l.qty,
            "unit_price": "On request" if l.unit_price is None else money_fmt(l.unit_price),
            "discount_percent": l.discount_percent,
            "gst_rate": l.gst_rate,
            "taxable": money_fmt(l.taxable_value),
            "amount": money_fmt(l.line_total),
        }
        for l in quote.lines.all()
    ]

    tax_rows = []
    if quote.supply_type == QuoteSupplyType.INTER_STATE:
        tax_rows.append(("IGST", money_fmt(quote.igst)))
    else:
        tax_rows.append(("CGST", money_fmt(quote.cgst)))
        tax_rows.append((quote.state_tax_label, money_fmt(quote.sgst)))

    context = {
        "quote_number": quote.number,
        "revision": f"R{quote.revision}",
        "quote_date": quote.quote_date.strftime("%d %b %Y"),
        "valid_until": quote.valid_until.strftime("%d %b %Y"),
        "customer_name": quote.company,
        "customer_attention": quote.attention,
        "customer_address": quote.address,
        "gstin": quote.gstin or "—",
        "seller_gstin": quote.seller_gstin or "—",
        "customer_region": f"{quote.state} ({quote.state_code})" if quote.state_code else quote.state,
        "items": item_rows,
        "subtotal": money_fmt(quote.subtotal),
        "discount_total": money_fmt(quote.discount_total),
        "taxable_amount": money_fmt(quote.taxable_amount),
        "tax_rows": tax_rows,
        "total": money_fmt(quote.total or 0),
        "notes": quote.notes,
        "terms": quote.terms,
        "accept_url": response_url or "",
    }

    body = (
        f"Please find quote {quote.number} revision {quote.revision}.\n"
        f"Total: ₹{quote.total or 0:,.2f}\n"
        f"Valid until: {quote.valid_until.strftime('%d %b %Y')}\n"
    )

    email = EmailMultiAlternatives(
        subject,
        body,
        settings.DEFAULT_FROM_EMAIL,
        recipients,
        cc=None if test_recipients else (quote.cc_emails or None),
        bcc=None if test_recipients else (quote.bcc_emails or None),
    )
    try:
        html_content = render_to_string("billing/quote-email.html", context)
        email.attach_alternative(html_content, "text/html")
    except Exception:
        pass

    email.send(fail_silently=False)

    if test_recipients:
        QuoteEvent.objects.create(
            quote=quote,
            kind="test_sent",
            detail=", ".join(recipients)[:300],
            actor=user,
        )
        return quote

    quote.status = QuoteStatus.SENT
    quote.sent_at = timezone.now()
    quote.save(update_fields=["status", "sent_at"])
    QuoteEvent.objects.create(
        quote=quote,
        kind="sent",
        detail=quote.buyer_email,
        actor=user,
    )
    return quote


@transaction.atomic
def revise_quote(quote: Quote, user=None) -> Quote:
    """Duplicate a SENT quote into a new DRAFT revision."""
    if quote.status != QuoteStatus.SENT:
        raise ValueError("Only sent quotes can be revised.")

    lines = list(quote.lines.all())
    quote.pk = None
    quote._state.adding = True
    quote.revision += 1
    quote.status = QuoteStatus.DRAFT
    quote.sent_at = None
    quote.accepted_at = None
    quote.accept_token = token_urlsafe(32)
    quote.quote_date = timezone.localdate()
    quote.created_by = user
    quote.created_by_email = user.email if user else ""
    quote.save()

    for line in lines:
        line.pk = None
        line._state.adding = True
        line.quote = quote
        line.save()

    recalculate_quote(quote)
    QuoteEvent.objects.create(
        quote=quote,
        kind="revised",
        actor=user,
        detail=f"Revision R{quote.revision} created",
    )
    return quote


@transaction.atomic
def respond_to_quote(token: str, action: str) -> Quote:
    """Handle accept / reject from client link."""
    quote = Quote.objects.select_for_update().get(accept_token=token)
    if quote.status != QuoteStatus.SENT:
        raise ValueError("Only sent quotes can be accepted or rejected.")
    if quote.valid_until < timezone.localdate():
        quote.status = QuoteStatus.EXPIRED
        quote.save(update_fields=["status"])
        QuoteEvent.objects.create(quote=quote, kind="expired", detail="Validity period passed")
        return quote

    if action == "accept":
        quote.status = QuoteStatus.ACCEPTED
        quote.accepted_at = timezone.now()
        quote.save(update_fields=["status", "accepted_at"])
        QuoteEvent.objects.create(quote=quote, kind="accepted", detail="Accepted by customer")
    elif action == "reject":
        quote.status = QuoteStatus.REJECTED
        quote.save(update_fields=["status"])
        QuoteEvent.objects.create(quote=quote, kind="rejected", detail="Rejected by customer")
    else:
        raise ValueError(f"Unknown quote action: {action}")
    return quote


# ---------------------------------------------------------------------------
# Invoice Services
# ---------------------------------------------------------------------------

def _resolve_invoice_supply_type(invoice: Invoice) -> str:
    """Resolve buyer/seller GST supply type and update invoice state metadata."""
    seller_code, _, seller_gstin = get_seller_tax_settings()
    if seller_gstin:
        invoice.issuer = {**(invoice.issuer or default_issuer()), "gstin": seller_gstin}
    buyer_code = gst.resolve_state_code(invoice.gstin, invoice.state)
    stype = gst.supply_type(seller_code, buyer_code or seller_code)
    invoice.state_code = buyer_code or ""
    invoice.is_interstate = (stype == gst.INTER_STATE)
    return stype


def _compute_line_amounts(
    *,
    quantity: Decimal,
    unit_price: Decimal,
    discount_percent: Decimal,
    gst_rate: Decimal,
    supply_type: str,
) -> dict:
    """Compute discount, taxable value, CGST/SGST/IGST, and total for a single line item."""
    return gst.compute_line(
        quantity=quantity,
        unit_price=unit_price,
        discount_percent=discount_percent,
        gst_rate=gst_rate,
        stype=supply_type,
    )


@transaction.atomic
def save_invoice(
    invoice: Invoice,
    items_data: list[dict] | None = None,
    *,
    raise_now: bool = False,
    discount_amount_updated: bool = False,
) -> Invoice:
    """Save an invoice and calculate its itemized GST amounts."""
    if not invoice.issuer:
        invoice.issuer = default_issuer()

    stype = _resolve_invoice_supply_type(invoice)

    if not invoice.terms:
        invoice.terms = default_terms()
    invoice.due_days = invoice.due_days or default_due_days()
    invoice.due_date = invoice.issue_date + timedelta(days=invoice.due_days)

    old_items_discount = ZERO
    if invoice.pk and items_data is not None and not discount_amount_updated:
        old_items_discount = sum(
            (i.discount_amount for i in invoice.items.all()),
            ZERO,
        )

    invoice.save()

    if items_data is not None:
        if not discount_amount_updated:
            invoice.discount_amount = max(
                (invoice.discount_amount or ZERO) - old_items_discount,
                ZERO,
            )
        invoice.items.all().delete()
        new_items = []
        for idx, item in enumerate(items_data, start=1):
            qty = Decimal(str(item.get("quantity", 1)))
            rate = Decimal(str(item.get("unit_price", 0)))
            disc_pct = Decimal(str(item.get("discount_percent", 0)))
            gst_rate = Decimal(str(item.get("gst_rate", 18)))
            computed = _compute_line_amounts(
                quantity=qty,
                unit_price=rate,
                discount_percent=disc_pct,
                gst_rate=gst_rate,
                supply_type=stype,
            )

            new_items.append(
                InvoiceItem(
                    invoice=invoice,
                    position=idx,
                    line_type=item.get("line_type", "custom_service"),
                    resource=item.get("resource"),
                    resource_variant=item.get("resource_variant"),
                    date=item.get("date"),
                    description=item.get("description", "Item"),
                    hsn_sac=item.get("hsn_sac", ""),
                    specification=item.get("specification", ""),
                    quantity=qty,
                    uom=item.get("uom", Uom.PCS),
                    unit_price=rate,
                    discount_percent=disc_pct,
                    lead_time=item.get("lead_time", ""),
                    gst_rate=gst_rate,
                    **computed,
                )
            )
        if new_items:
            InvoiceItem.objects.bulk_create(new_items)

    invoice.recalculate_totals()

    if invoice.paid_amount > ZERO:
        invoice.refresh_payment_status()

    if raise_now:
        invoice = issue_invoice(invoice)

    return invoice


@transaction.atomic
def issue_invoice(invoice: Invoice, *, due_date=None) -> Invoice:
    """Issue a draft invoice, assigning the next sequential number."""
    if invoice.status not in {InvoiceStatus.DRAFT, InvoiceStatus.ISSUED}:
        raise BillingError("Only a draft invoice can be issued.")

    if not invoice.invoice_number:
        invoice.invoice_number = next_invoice_number(invoice.issue_date)

    if due_date:
        invoice.due_date = due_date
    elif not invoice.due_date:
        invoice.due_date = invoice.issue_date + timedelta(days=invoice.due_days)

    invoice.status = InvoiceStatus.ISSUED
    invoice.save(update_fields=["invoice_number", "due_date", "status", "updated_at"])
    invoice.refresh_payment_status()
    return invoice


@transaction.atomic
def void_invoice(invoice: Invoice) -> Invoice:
    """Mark an invoice as VOID."""
    if invoice.status == InvoiceStatus.VOID:
        raise BillingError("Invoice is already void.")
    invoice.status = InvoiceStatus.VOID
    invoice.save(update_fields=["status", "updated_at"])
    return invoice


def validate_invoice_payment_amount(
    invoice: Invoice,
    amount: Decimal,
    *,
    reference: str = "",
) -> None:
    """Ensure an invoice can accept a payment without exceeding balance or duplicating reference."""
    if invoice.status in {
        InvoiceStatus.DRAFT,
        InvoiceStatus.VOID,
        InvoiceStatus.CANCELLED,
        InvoiceStatus.REFUNDED,
    }:
        raise BillingError("Payments cannot be recorded against a draft, void, cancelled, or refunded invoice.")
    balance_due = invoice.balance_due
    if invoice.status == InvoiceStatus.PAID or balance_due <= ZERO:
        raise BillingError("Invoice is already fully paid.")
    if amount <= ZERO:
        raise BillingError("Payment amount must be greater than zero.")
    if amount > balance_due:
        raise BillingError(f"Payment amount {amount} exceeds remaining balance {balance_due}.")
    ref = (reference or "").strip()
    if ref and Payment.objects.filter(invoice=invoice, reference=ref).exists():
        raise BillingError(f"A payment with reference '{ref}' already exists for this invoice.")


@transaction.atomic
def record_payment(
    invoice: Invoice,
    *,
    amount: Decimal,
    method: str,
    reference: str = "",
    paid_at=None,
    user=None,
    is_verified: bool = True,
) -> Payment:
    """Record a payment against an issued invoice."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    ref = (reference or "").strip()
    validate_invoice_payment_amount(invoice, amount, reference=ref)

    raw_method = str(method or "").strip().lower()
    method = PAYMENT_METHOD_NORMALIZE.get(raw_method, raw_method.upper() if raw_method else PaymentMethod.CASH)

    payment = Payment.objects.create(
        invoice=invoice,
        patient=invoice.patient,
        amount=amount,
        currency=invoice.currency,
        method=method,
        reference=ref,
        paid_date=paid_at or timezone.now(),
        is_verified=is_verified,
        recorded_by=user,
    )
    invoice.recalculate_payments()
    return payment


@transaction.atomic
def create_invoice_from_quote(quote: Quote, *, issue_now: bool = False) -> Invoice:
    """Convert an accepted or draft Quote into an Invoice with line items."""
    recalculate_quote(quote)

    invoice = Invoice.objects.create(
        quote=quote,
        patient=quote.patient,
        venue=quote.venue,
        service=quote.service,
        resource=quote.resource,
        booking_entity=quote.booking_entity,
        customer_name=quote.company,
        attention=quote.attention,
        address=quote.address,
        buyer_email=quote.buyer_email,
        cc_emails=quote.cc_emails,
        bcc_emails=quote.bcc_emails,
        gstin=quote.gstin,
        state=quote.state,
        state_code=quote.state_code,
        is_interstate=(quote.supply_type == QuoteSupplyType.INTER_STATE),
        ship_to=quote.ship_to,
        your_ref=quote.number,
        terms=quote.terms or default_terms(),
        notes=quote.notes,
        status=InvoiceStatus.DRAFT,
    )

    items_data = [
        {
            "description": l.item,
            "hsn_sac": l.hsn_sac,
            "specification": l.specification,
            "quantity": l.qty,
            "uom": l.uom,
            "unit_price": l.unit_price or ZERO,
            "discount_percent": l.discount_percent,
            "gst_rate": l.gst_rate,
        }
        for l in quote.lines.all()
    ]
    return save_invoice(invoice, items_data, raise_now=issue_now)


# ---------------------------------------------------------------------------
# Email Delivery
# ---------------------------------------------------------------------------

def send_invoice_email(invoice: Invoice, user=None, *, test_recipients=None) -> Invoice:
    """
    Send an Invoice to the customer / buyer via email.
    Attaches responsive HTML layout and optional generated PDF.
    """
    recipients = test_recipients or ([invoice.buyer_email] if invoice.buyer_email else [])
    if not recipients and invoice.patient and invoice.patient.email:
        recipients = [invoice.patient.email]

    if not recipients:
        raise ValueError("Cannot send invoice: No recipient email address found.")

    subject = f"{'[TEST] ' if test_recipients else ''}Invoice {invoice.invoice_number or 'DRAFT'}"
    money_fmt = lambda v: f"₹{v:,.2f}"

    item_rows = []
    if invoice.pk:
        item_rows = [
            {
                "serial": it.position,
                "description": it.description,
                "specification": it.specification,
                "hsn_sac": it.hsn_sac or "—",
                "uom": it.get_uom_display(),
                "quantity": it.quantity,
                "unit_price": money_fmt(it.unit_price),
                "discount_percent": it.discount_percent,
                "gst_rate": it.gst_rate,
                "taxable_value": money_fmt(it.taxable_value),
                "amount": money_fmt(it.amount),
            }
            for it in invoice.items.all()
        ]

    issuer = invoice.issuer or default_issuer()
    tax_rows = []
    if invoice.is_interstate:
        tax_rows.append(("IGST", money_fmt(invoice.igst_amount)))
    else:
        tax_rows.append(("CGST", money_fmt(invoice.cgst_amount)))
        tax_rows.append(("SGST", money_fmt(invoice.sgst_amount)))

    target_name = ""
    if invoice.venue:
        target_name = f"Venue: {invoice.venue.name}"
    elif invoice.service:
        target_name = f"Service: {invoice.service.name}"
    elif invoice.resource:
        target_name = f"Resource: {invoice.resource.name}"

    context = {
        "invoice_number": invoice.invoice_number or "DRAFT",
        "status": invoice.get_status_display(),
        "issue_date": invoice.issue_date.strftime("%d %b %Y"),
        "due_date": invoice.due_date.strftime("%d %b %Y") if invoice.due_date else "On receipt",
        "customer_name": invoice.customer_name or (invoice.patient.get_full_name() if invoice.patient else "Customer"),
        "customer_attention": invoice.attention,
        "customer_address": invoice.address,
        "customer_gstin": invoice.gstin or "—",
        "customer_state": invoice.state,
        "ship_to": invoice.ship_to or "Same as billing address",
        "your_ref": invoice.your_ref or "—",
        "target_entity": target_name,
        "seller_name": issuer.get("company_name", "Healthcare Services"),
        "seller_address": issuer.get("company_address", ""),
        "seller_gstin": issuer.get("gstin", "—"),
        "contact_email": user.email if user else issuer.get("contact_email", ""),
        "items": item_rows,
        "subtotal": money_fmt(invoice.subtotal),
        "discount_amount": money_fmt(invoice.discount_amount),
        "tax_rows": tax_rows,
        "tax_amount": money_fmt(invoice.tax_amount),
        "total_amount": money_fmt(invoice.total_amount),
        "paid_amount": money_fmt(invoice.paid_amount),
        "balance_due": money_fmt(invoice.balance_due),
        "terms": invoice.terms,
        "notes": invoice.notes,
        "currency": invoice.currency,
    }

    plain_text = (
        f"Dear {context['customer_name']},\n\n"
        f"Please find your invoice {context['invoice_number']}.\n"
        f"Issue Date: {context['issue_date']}\n"
        f"Due Date: {context['due_date']}\n"
        f"Total Amount: ₹{invoice.total_amount:,.2f}\n"
        f"Balance Due: ₹{invoice.balance_due:,.2f}\n\n"
        f"Thank you for choosing {context['seller_name']}."
    )

    email = EmailMultiAlternatives(
        subject,
        plain_text,
        settings.DEFAULT_FROM_EMAIL,
        recipients,
        cc=None if test_recipients else (invoice.cc_emails or None),
        bcc=None if test_recipients else (invoice.bcc_emails or None),
    )

    try:
        html_body = render_to_string("billing/invoice-email.html", context)
        email.attach_alternative(html_body, "text/html")
    except Exception as e:
        logger.warning("Could not render HTML invoice template: %s", e)

    if invoice.pdf and not test_recipients:
        try:
            invoice.pdf.seek(0)
            email.attach(
                f"Invoice-{invoice.invoice_number or invoice.id}.pdf",
                invoice.pdf.read(),
                "application/pdf",
            )
        except Exception as e:
            logger.warning("Failed to attach PDF to invoice email: %s", e)

    email.send(fail_silently=False)

    if not test_recipients:
        invoice.sent_at = timezone.now()
        invoice.save(update_fields=["sent_at"])

    return invoice


# ---------------------------------------------------------------------------
# WhatsApp Delivery (Fast2SMS)
# ---------------------------------------------------------------------------

FAST2SMS_WHATSAPP_BASE_URL = "https://www.fast2sms.com/dev/whatsapp"


def _normalize_indian_mobile(phone: str) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) != 10:
        raise BillingError("Fast2SMS requires a valid 10-digit Indian mobile number.")
    return digits


def _sanitize_whatsapp_variable(value: object) -> str:
    text = str(value if value is not None else "").replace("|", " ")
    return " ".join(text.split())


def _resolve_tenant_name(invoice: Invoice) -> str:
    tenant = getattr(connection, "tenant", None)
    if tenant is not None and getattr(connection, "schema_name", None) != get_public_schema_name():
        name = (getattr(tenant, "name", "") or "").strip()
        if name:
            return name
    issuer = invoice.issuer or default_issuer()
    return (issuer.get("company_name") or "O-hm Care").strip()


def _sanitize_pdf_filename(raw_name: str | None, fallback_number: str, invoice_id: int) -> str:
    base = (raw_name or "").replace("\\", "/").split("/")[-1].strip()
    if base:
        stem = re.sub(r"\.pdf$", "", base, flags=re.IGNORECASE)
        safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")
        if safe_stem:
            return f"{safe_stem}.pdf"
    safe_num = re.sub(r"[^A-Za-z0-9._-]+", "-", fallback_number).strip("-.") or str(invoice_id)
    return f"Invoice-{safe_num}.pdf"


def _resolve_invoice_media_file(
    invoice: Invoice,
    media_file=None,
) -> tuple[bytes, str, str]:
    invoice_number = invoice.invoice_number or f"DRAFT-{invoice.id}"

    if media_file is not None:
        if hasattr(media_file, "seek"):
            media_file.seek(0)
        file_bytes = media_file.read()
        if not file_bytes:
            raise BillingError("Uploaded PDF file is empty.")
        filename = _sanitize_pdf_filename(getattr(media_file, "name", None), invoice_number, invoice.id)
        content_type = (getattr(media_file, "content_type", "") or "").strip() or "application/pdf"
        if filename.lower().endswith(".pdf"):
            content_type = "application/pdf"
        return file_bytes, filename, content_type

    if invoice.pdf:
        try:
            with invoice.pdf.open("rb") as stored_file:
                file_bytes = stored_file.read()
        except Exception as exc:
            raise BillingError(f"Could not read invoice PDF file: {exc}") from exc
        if not file_bytes:
            raise BillingError("Attached invoice PDF file is empty.")
        filename = _sanitize_pdf_filename(getattr(invoice.pdf, "name", None), invoice_number, invoice.id)
        return file_bytes, filename, "application/pdf"

    raise BillingError(
        "Cannot send invoice via WhatsApp: No PDF file provided. "
        "Upload a 'file' in the request body or attach a PDF to this invoice."
    )


def _extract_fast2sms_error(result: object, fallback: str) -> str:
    if isinstance(result, dict):
        err = result.get("error")
        if isinstance(err, dict):
            details = (err.get("error_data") or {}).get("details") if isinstance(err.get("error_data"), dict) else None
            msg = err.get("message")
            if details and msg:
                return f"{msg} ({details})"
            if msg:
                return str(msg)
        elif err:
            return str(err)
        message = result.get("message")
        if isinstance(message, list):
            joined = "; ".join(str(m) for m in message if m)
            if joined:
                return joined
        elif message:
            return str(message)
        errors = result.get("errors")
        if isinstance(errors, dict) and errors:
            parts = []
            for key, val in errors.items():
                if isinstance(val, list):
                    parts.append(f"{key}: {', '.join(str(v) for v in val)}")
                else:
                    parts.append(f"{key}: {val}")
            if parts:
                return "; ".join(parts)
    return fallback


def _parse_fast2sms_response(response: requests.Response, default_error: str) -> dict:
    try:
        result = response.json()
    except ValueError as exc:
        if response.status_code >= 400:
            response.raise_for_status()
        raise RuntimeError("Fast2SMS returned an invalid response.") from exc

    if response.status_code >= 400:
        if isinstance(result, dict) and (
            result.get("return") is False or result.get("errors") or result.get("error")
        ):
            raise BillingError(_extract_fast2sms_error(result, default_error))
        response.raise_for_status()

    if not isinstance(result, dict):
        raise RuntimeError("Fast2SMS returned an unexpected response payload.")

    if result.get("return") is False or result.get("status") is False or result.get("error"):
        raise BillingError(_extract_fast2sms_error(result, default_error))

    return result


def _get_fast2sms_whatsapp_config() -> tuple[str, str, str, str, str]:
    auth_key = getattr(settings, "FAST2SMS_AUTH_KEY", "").strip()
    phone_number_id = getattr(settings, "FAST2SMS_WHATSAPP_PHONE_NUMBER_ID", "").strip()
    api_version = (getattr(settings, "FAST2SMS_WHATSAPP_API_VERSION", "v26.0") or "v26.0").strip().strip("/")
    template_name = (getattr(settings, "FAST2SMS_INVOICE_TEMPLATE_NAME", "send_invoice") or "send_invoice").strip()
    template_language = (getattr(settings, "FAST2SMS_INVOICE_TEMPLATE_LANGUAGE", "en") or "en").strip()

    if not auth_key or not phone_number_id:
        raise ImproperlyConfigured(
            "Configure FAST2SMS_AUTH_KEY and FAST2SMS_WHATSAPP_PHONE_NUMBER_ID "
            "to upload media and send WhatsApp invoices."
        )
    return auth_key, phone_number_id, api_version, template_name, template_language


def upload_whatsapp_media(
    *,
    file_bytes: bytes,
    filename: str,
    content_type: str = "application/pdf",
    auth_key: str | None = None,
    phone_number_id: str | None = None,
    api_version: str | None = None,
) -> str:
    """Upload a media file via Fast2SMS WhatsApp Media API and return its media_id."""
    if not auth_key or not phone_number_id or not api_version:
        cfg_auth, cfg_phone_id, cfg_version, _, _ = _get_fast2sms_whatsapp_config()
        auth_key = auth_key or cfg_auth
        phone_number_id = phone_number_id or cfg_phone_id
        api_version = api_version or cfg_version

    upload_url = f"{FAST2SMS_WHATSAPP_BASE_URL}/{api_version}/{phone_number_id}/media"
    response = requests.post(
        upload_url,
        headers={"authorization": auth_key},
        data={
            "messaging_product": "whatsapp",
            "type": content_type,
        },
        files={"file": (filename, file_bytes, content_type)},
        timeout=30,
    )
    result = _parse_fast2sms_response(response, "Fast2SMS rejected the media upload request.")
    media_id = str(result.get("id") or result.get("media_id") or "").strip()
    if not media_id:
        raise RuntimeError("Fast2SMS media upload response did not include a media id.")
    return media_id


def send_invoice_whatsapp(
    invoice: Invoice,
    *,
    phone: str,
    media_file=None,
) -> dict:
    """
    Upload an invoice PDF via Fast2SMS WhatsApp Media API and send it using the
    approved `send_invoice` template via Fast2SMS Cloud API (`messages`).
    """
    auth_key, phone_number_id, api_version, template_name, template_language = (
        _get_fast2sms_whatsapp_config()
    )

    mobile = _normalize_indian_mobile(phone)
    file_bytes, document_filename, content_type = _resolve_invoice_media_file(
        invoice,
        media_file=media_file,
    )
    media_id = upload_whatsapp_media(
        file_bytes=file_bytes,
        filename=document_filename,
        content_type=content_type,
        auth_key=auth_key,
        phone_number_id=phone_number_id,
        api_version=api_version,
    )

    full_name = _sanitize_whatsapp_variable(
        invoice.customer_name
        or (invoice.patient.get_full_name() if invoice.patient else "")
        or "Customer"
    )
    invoice_number = _sanitize_whatsapp_variable(
        invoice.invoice_number or f"DRAFT-{invoice.id}"
    )
    amount = _sanitize_whatsapp_variable(f"{_money(invoice.total_amount):,.2f}")
    tenant_name = _sanitize_whatsapp_variable(_resolve_tenant_name(invoice))

    messages_url = f"{FAST2SMS_WHATSAPP_BASE_URL}/{api_version}/{phone_number_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": f"91{mobile}",
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": template_language},
            "components": [
                {
                    "type": "header",
                    "parameters": [
                        {
                            "type": "document",
                            "document": {
                                "id": media_id,
                                "filename": document_filename,
                            },
                        }
                    ],
                },
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "parameter_name": "full_name", "text": full_name},
                        {"type": "text", "parameter_name": "invoice_number", "text": invoice_number},
                        {"type": "text", "parameter_name": "amount", "text": amount},
                        {"type": "text", "parameter_name": "tenant_name", "text": tenant_name},
                    ],
                },
            ],
        },
    }

    response = requests.post(
        messages_url,
        json=payload,
        headers={"authorization": auth_key, "Content-Type": "application/json"},
        timeout=15,
    )
    result = _parse_fast2sms_response(response, "Fast2SMS rejected the WhatsApp delivery request.")

    messages = result.get("messages") if isinstance(result.get("messages"), list) else []
    first_message = messages[0] if messages and isinstance(messages[0], dict) else {}
    request_id = first_message.get("id") or result.get("request_id")
    message_status = first_message.get("message_status")

    invoice.sent_at = timezone.now()
    invoice.save(update_fields=["sent_at"])

    return {
        "invoice_id": invoice.id,
        "invoice_number": invoice.invoice_number or f"DRAFT-{invoice.id}",
        "phone": mobile,
        "media_id": media_id,
        "request_id": request_id,
        "message_status": message_status,
        "document_filename": document_filename,
        "variables": {
            "full_name": full_name,
            "invoice_number": invoice_number,
            "amount": amount,
            "tenant_name": tenant_name,
        },
        "sent_at": invoice.sent_at,
    }


# ---------------------------------------------------------------------------
# Resource-to-Patient Mapping & Month-End Aggregate Resource Invoice
# ---------------------------------------------------------------------------

def month_period_bounds(target_date: date) -> tuple[datetime, datetime, date]:
    """Return aware (period_start, period_end, month_end_date) for target_date's calendar month."""
    first_day = target_date.replace(day=1)
    last_day = target_date.replace(day=calendar.monthrange(target_date.year, target_date.month)[1])
    tz = timezone.get_current_timezone()
    period_start = timezone.make_aware(datetime.combine(first_day, time.min), tz)
    period_end = timezone.make_aware(datetime.combine(last_day, time.max.replace(microsecond=0)), tz)
    return period_start, period_end, last_day


def _resolve_resource_unit_price(resource, resource_variant, uom: str) -> Decimal:
    """Resolve default unit price from variant, daily rental rate, or default no-option variant."""
    if resource_variant is not None:
        return _money(resource_variant.price)
    if uom == Uom.DAY and resource.rent_price_per_unit_per_day:
        return _money(resource.rent_price_per_unit_per_day)
    default_variant = resource.variants.filter(option_values={}, is_active=True).first()
    if default_variant is not None:
        return _money(default_variant.price)
    return _money(resource.rent_price_per_unit_per_day)


def _variant_label(resource_variant) -> str:
    if resource_variant is None:
        return ""
    opts = resource_variant.option_values if isinstance(resource_variant.option_values, dict) else {}
    return " / ".join(str(v) for v in opts.values())


def _build_resource_item_description(resource, resource_variant, description: str = "") -> str:
    if description and description.strip():
        return description.strip()[:255]
    label = _variant_label(resource_variant)
    text = f"{resource.name} - {label}" if label else resource.name
    return text[:255]


def _build_resource_item_specification(resource_variant, specification: str = "") -> str:
    if specification and specification.strip():
        return specification.strip()[:255]
    return _variant_label(resource_variant)[:255]


def recalculate_resource_invoice(invoice: Invoice) -> Invoice:
    """Recalculate invoice totals from items, zeroing totals when all items are removed."""
    if invoice.items.exists():
        invoice.recalculate_from_items(preserve_invoice_discount=False)
        Invoice.objects.filter(pk=invoice.pk).update(taxable_amount=invoice.subtotal)
        invoice.taxable_amount = invoice.subtotal
        return invoice

    invoice.subtotal = ZERO
    invoice.discount_amount = ZERO
    invoice.taxable_amount = ZERO
    invoice.cgst_amount = ZERO
    invoice.sgst_amount = ZERO
    invoice.igst_amount = ZERO
    invoice.tax_amount = ZERO
    invoice.total_amount = ZERO
    invoice.remaining_amount = invoice.balance_due
    Invoice.objects.filter(pk=invoice.pk).update(
        subtotal=invoice.subtotal,
        discount_amount=invoice.discount_amount,
        taxable_amount=invoice.taxable_amount,
        cgst_amount=invoice.cgst_amount,
        sgst_amount=invoice.sgst_amount,
        igst_amount=invoice.igst_amount,
        tax_amount=invoice.tax_amount,
        total_amount=invoice.total_amount,
        remaining_amount=invoice.remaining_amount,
    )
    return invoice


@transaction.atomic
def get_or_create_patient_monthly_resource_invoice(patient: Patient, billing_date: date) -> Invoice:
    """Return the open monthly resource Invoice for patient in billing_date's month, or create one."""
    existing = (
        Invoice.objects.filter(
            patient=patient,
            invoice_type_tag=InvoiceType.RESOURCE,
            booking_entity=BookingEntity.RESOURCE,
            secondary_order__isnull=True,
            ternary_order__isnull=True,
            status=InvoiceStatus.DRAFT,
            period_end__year=billing_date.year,
            period_end__month=billing_date.month,
        )
        .order_by("-id")
        .first()
    )
    if existing is not None:
        return existing

    period_start, period_end, month_end_date = month_period_bounds(billing_date)
    due_days = default_due_days()
    invoice = Invoice(
        patient=patient,
        user=patient.registered_by,
        invoice_type_tag=InvoiceType.RESOURCE,
        booking_entity=BookingEntity.RESOURCE,
        status=InvoiceStatus.DRAFT,
        period_start=period_start,
        period_end=period_end,
        issue_date=month_end_date,
        due_days=due_days,
        due_date=month_end_date + timedelta(days=due_days),
        issuer=default_issuer(),
        terms=default_terms(),
    )
    _resolve_invoice_supply_type(invoice)
    invoice.save()
    return invoice


@transaction.atomic
def create_patient_resource_mapping(
    *,
    patient: Patient,
    mapping_date: date,
    resource,
    resource_variant=None,
    quantity: Decimal = Decimal("1.00"),
    uom: str = Uom.PCS,
    unit_price: Decimal | None = None,
    discount_percent: Decimal = ZERO,
    gst_rate: Decimal = Decimal("18.00"),
    hsn_sac: str = "",
    specification: str = "",
    description: str = "",
    lead_time: str = "",
) -> InvoiceItem:
    """Map a resource (and optional variant) to a patient on a date as an InvoiceItem on their monthly Invoice."""
    invoice = get_or_create_patient_monthly_resource_invoice(patient, mapping_date)
    supply_type = _resolve_invoice_supply_type(invoice)

    resolved_price = (
        _money(unit_price)
        if unit_price is not None
        else _resolve_resource_unit_price(resource, resource_variant, uom)
    )
    computed = _compute_line_amounts(
        quantity=Decimal(str(quantity)),
        unit_price=resolved_price,
        discount_percent=Decimal(str(discount_percent)),
        gst_rate=Decimal(str(gst_rate)),
        supply_type=supply_type,
    )
    next_pos = (invoice.items.aggregate(max_pos=Max("position"))["max_pos"] or 0) + 1

    item = InvoiceItem.objects.create(
        invoice=invoice,
        position=next_pos,
        line_type=InvoiceLineType.RESOURCE,
        resource=resource,
        resource_variant=resource_variant,
        date=mapping_date,
        description=_build_resource_item_description(resource, resource_variant, description),
        hsn_sac=hsn_sac,
        specification=_build_resource_item_specification(resource_variant, specification),
        quantity=quantity,
        uom=uom,
        unit_price=resolved_price,
        discount_percent=discount_percent,
        lead_time=lead_time,
        gst_rate=gst_rate,
        **computed,
    )
    recalculate_resource_invoice(invoice)
    return item


@transaction.atomic
def update_patient_resource_mapping(item: InvoiceItem, **updates) -> InvoiceItem:
    """Update a resource-to-patient InvoiceItem and recalculate affected monthly invoice(s)."""
    old_invoice = item.invoice
    if old_invoice.status not in {InvoiceStatus.DRAFT, InvoiceStatus.ISSUED}:
        raise BillingError("Only mappings on draft or newly issued invoices can be updated.")

    new_patient = updates.get("patient", old_invoice.patient)
    new_date = updates.get("date", item.date or timezone.localdate())
    new_resource = updates.get("resource", item.resource)
    new_variant = updates.get("resource_variant", item.resource_variant)
    new_uom = updates.get("uom", item.uom)

    period_changed = (
        new_patient.pk != old_invoice.patient_id
        or not old_invoice.period_end
        or old_invoice.period_end.year != new_date.year
        or old_invoice.period_end.month != new_date.month
    )
    if period_changed:
        if old_invoice.paid_amount > ZERO:
            raise BillingError("Cannot move a mapping out of an invoice that already has payments.")
        target_invoice = get_or_create_patient_monthly_resource_invoice(new_patient, new_date)
        item.invoice = target_invoice
        item.position = (target_invoice.items.aggregate(max_pos=Max("position"))["max_pos"] or 0) + 1
    else:
        target_invoice = old_invoice

    resource_changed = (
        ("resource" in updates and updates["resource"] != item.resource)
        or ("resource_variant" in updates and updates["resource_variant"] != item.resource_variant)
        or ("uom" in updates and updates["uom"] != item.uom)
    )
    if "unit_price" in updates and updates["unit_price"] is not None:
        resolved_price = _money(updates["unit_price"])
    elif resource_changed and new_resource is not None:
        resolved_price = _resolve_resource_unit_price(new_resource, new_variant, new_uom)
    else:
        resolved_price = item.unit_price

    if "description" in updates and updates["description"]:
        resolved_desc = updates["description"].strip()[:255]
    elif resource_changed and new_resource is not None:
        resolved_desc = _build_resource_item_description(new_resource, new_variant)
    else:
        resolved_desc = item.description

    if "specification" in updates and updates["specification"] is not None:
        resolved_spec = updates["specification"].strip()[:255]
    elif resource_changed:
        resolved_spec = _build_resource_item_specification(new_variant)
    else:
        resolved_spec = item.specification

    item.resource = new_resource
    item.resource_variant = new_variant
    item.date = new_date
    item.uom = new_uom
    item.quantity = updates.get("quantity", item.quantity)
    item.unit_price = resolved_price
    item.discount_percent = updates.get("discount_percent", item.discount_percent)
    item.gst_rate = updates.get("gst_rate", item.gst_rate)
    item.hsn_sac = updates.get("hsn_sac", item.hsn_sac)
    item.lead_time = updates.get("lead_time", item.lead_time)
    item.description = resolved_desc
    item.specification = resolved_spec

    supply_type = _resolve_invoice_supply_type(target_invoice)
    computed = _compute_line_amounts(
        quantity=Decimal(str(item.quantity)),
        unit_price=Decimal(str(item.unit_price)),
        discount_percent=Decimal(str(item.discount_percent)),
        gst_rate=Decimal(str(item.gst_rate)),
        supply_type=supply_type,
    )
    for field_name, val in computed.items():
        setattr(item, field_name, val)
    item.save()

    recalculate_resource_invoice(target_invoice)
    if old_invoice.pk != target_invoice.pk:
        recalculate_resource_invoice(old_invoice)
    return item


@transaction.atomic
def delete_patient_resource_mapping(item: InvoiceItem) -> None:
    """Remove a resource-to-patient InvoiceItem and recalculate its monthly Invoice."""
    invoice = item.invoice
    if invoice.status not in {InvoiceStatus.DRAFT, InvoiceStatus.ISSUED}:
        raise BillingError("Only mappings on draft or newly issued invoices can be deleted.")
    if invoice.paid_amount > ZERO:
        raise BillingError("Cannot delete a mapping from an invoice that already has payments.")
    item.delete()
    recalculate_resource_invoice(invoice)


def aggregate_resource_invoice_items(invoice: Invoice) -> list[dict]:
    """Group an invoice's resource line items by resource, variant, UOM, rate, discount, and GST."""
    grouped: dict[tuple, dict] = {}
    items = invoice.items.select_related("resource", "resource_variant").order_by("date", "position", "id")

    for item in items:
        key = (
            item.resource_id,
            item.resource_variant_id,
            item.uom,
            item.unit_price,
            item.discount_percent,
            item.gst_rate,
        )
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "resource": item.resource_id,
                "resource_name": item.resource.name if item.resource_id else item.description,
                "resource_variant": item.resource_variant_id,
                "resource_variant_label": _variant_label(item.resource_variant) or None,
                "uom": item.uom,
                "unit_price": item.unit_price,
                "discount_percent": item.discount_percent,
                "gst_rate": item.gst_rate,
                "total_quantity": ZERO,
                "discount_amount": ZERO,
                "taxable_value": ZERO,
                "cgst_amount": ZERO,
                "sgst_amount": ZERO,
                "igst_amount": ZERO,
                "total_amount": ZERO,
                "dates": set(),
                "entry_count": 0,
            }
            grouped[key] = entry

        entry["total_quantity"] += item.quantity
        entry["discount_amount"] += item.discount_amount
        entry["taxable_value"] += item.taxable_value
        entry["cgst_amount"] += item.cgst_amount
        entry["sgst_amount"] += item.sgst_amount
        entry["igst_amount"] += item.igst_amount
        entry["total_amount"] += item.amount
        if item.date:
            entry["dates"].add(item.date.isoformat())
        entry["entry_count"] += 1

    result = []
    for entry in grouped.values():
        result.append({
            "resource": entry["resource"],
            "resource_name": entry["resource_name"],
            "resource_variant": entry["resource_variant"],
            "resource_variant_label": entry["resource_variant_label"],
            "uom": entry["uom"],
            "unit_price": f"{entry['unit_price']:.2f}",
            "discount_percent": f"{entry['discount_percent']:.2f}",
            "gst_rate": f"{entry['gst_rate']:.2f}",
            "total_quantity": f"{entry['total_quantity']:.2f}",
            "discount_amount": f"{entry['discount_amount']:.2f}",
            "taxable_value": f"{entry['taxable_value']:.2f}",
            "cgst_amount": f"{entry['cgst_amount']:.2f}",
            "sgst_amount": f"{entry['sgst_amount']:.2f}",
            "igst_amount": f"{entry['igst_amount']:.2f}",
            "total_amount": f"{entry['total_amount']:.2f}",
            "dates": sorted(entry["dates"]),
            "entry_count": entry["entry_count"],
        })
    return result


@transaction.atomic
def get_patient_month_end_resource_invoice(
    patient: Patient,
    year: int,
    month: int,
    *,
    issue_now: bool = False,
    invoice_id: int | None = None,
) -> tuple[Invoice | None, list[dict]]:
    """Retrieve (and optionally issue) the month-end resource Invoice and aggregated line summary."""
    qs = (
        Invoice.objects.select_related("patient", "user")
        .prefetch_related("items__resource", "items__resource_variant", "payments")
        .filter(
            patient=patient,
            invoice_type_tag=InvoiceType.RESOURCE,
            booking_entity=BookingEntity.RESOURCE,
            secondary_order__isnull=True,
            ternary_order__isnull=True,
            period_end__year=year,
            period_end__month=month,
        )
        .exclude(status__in=[InvoiceStatus.VOID, InvoiceStatus.CANCELLED])
    )
    if invoice_id is not None:
        qs = qs.filter(pk=invoice_id)

    invoice = qs.order_by("-id").first()
    if invoice is None:
        return None, []

    if issue_now and invoice.status == InvoiceStatus.DRAFT:
        invoice = issue_invoice(invoice)

    return invoice, aggregate_resource_invoice_items(invoice)
