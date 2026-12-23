from collections import defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce
from django_tenants.utils import get_public_schema_name, get_tenant_model, schema_context

from apps.billing.models import Invoice, Payment


ZERO = Decimal("0.00")


class Command(BaseCommand):
    help = (
        "Audit and repair invoices where paid_amount was inflated by "
        "double-counted amount_received or duplicate Payment references."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Persist repairs to the database (default: dry run).",
        )
        parser.add_argument(
            "--deduplicate-references",
            action="store_true",
            help=(
                "Delete duplicate Payment rows on the same invoice sharing the same "
                "non-empty external reference, amount, and method (keeps earliest)."
            ),
        )
        parser.add_argument(
            "--all-tenants",
            action="store_true",
            help="Run across all non-public tenant schemas.",
        )
        parser.add_argument(
            "--schema",
            action="append",
            dest="schemas",
            help="Target tenant schema name (repeatable).",
        )

    def _resolve_schemas(self, options) -> list[str]:
        public_schema = get_public_schema_name()
        Tenant = get_tenant_model()

        if options["all_tenants"] and options.get("schemas"):
            raise CommandError("Use either --all-tenants or --schema, not both.")

        if options["all_tenants"]:
            return list(
                Tenant.objects.exclude(schema_name=public_schema)
                .values_list("schema_name", flat=True)
                .order_by("schema_name")
            )

        if options.get("schemas"):
            requested = list(dict.fromkeys(options["schemas"]))
            existing = set(
                Tenant.objects.filter(schema_name__in=requested)
                .values_list("schema_name", flat=True)
            )
            missing = [s for s in requested if s not in existing or s == public_schema]
            if missing:
                raise CommandError(f"Unknown or public tenant schema(s): {', '.join(missing)}")
            return requested

        current = getattr(connection, "schema_name", public_schema)
        if current == public_schema:
            raise CommandError(
                "Currently on the public schema. Pass --schema <name> or --all-tenants."
            )
        return [current]

    def _process_schema(self, schema_name: str, *, apply: bool, dedup_refs: bool) -> dict:
        stats = {
            "duplicate_payments_removed": 0,
            "amount_received_cleared": 0,
            "invoices_recalculated": 0,
            "still_overpaid": 0,
        }

        with schema_context(schema_name):
            if dedup_refs:
                stats["duplicate_payments_removed"] += self._deduplicate_payments(
                    schema_name, apply=apply
                )

            candidates = (
                Invoice.objects
                .annotate(
                    payments_sum=Coalesce(Sum("payments__amount"), ZERO),
                    payments_count=Count("payments"),
                )
                .filter(
                    Q(payments_count__gt=0, amount_received__gt=ZERO)
                    | Q(payments_count__gt=0, paid_amount__gt=F("payments_sum"))
                    | Q(payments_count__gt=0, paid_amount__lt=F("payments_sum"))
                    | Q(paid_amount__gt=F("total_amount"))
                )
                .order_by("id")
            )

            for inv in candidates:
                expected_paid = inv.payments_sum if inv.payments_count > 0 else (inv.amount_received or ZERO)
                clear_amount_received = inv.payments_count > 0 and (inv.amount_received or ZERO) > ZERO
                needs_recalc = (
                    inv.paid_amount != expected_paid
                    or inv.remaining_amount != max(inv.total_amount - expected_paid, ZERO)
                )

                if clear_amount_received or needs_recalc:
                    self.stdout.write(
                        f"[{schema_name}] Invoice {inv.invoice_number or inv.id}: "
                        f"total={inv.total_amount}, paid={inv.paid_amount} -> {expected_paid}, "
                        f"amount_received={inv.amount_received}"
                        f"{' (clear amount_received)' if clear_amount_received else ''}"
                    )

                if apply and (clear_amount_received or needs_recalc):
                    with transaction.atomic():
                        locked = Invoice.objects.select_for_update().get(pk=inv.pk)
                        if clear_amount_received:
                            locked.amount_received = ZERO
                            locked.save(update_fields=["amount_received", "updated_at"])
                        locked.recalculate_payments()
                        expected_paid = locked.paid_amount

                if clear_amount_received:
                    stats["amount_received_cleared"] += 1
                if needs_recalc:
                    stats["invoices_recalculated"] += 1

                if expected_paid > inv.total_amount:
                    stats["still_overpaid"] += 1
                    self.stdout.write(
                        self.style.WARNING(
                            f"[{schema_name}] Invoice {inv.invoice_number or inv.id} "
                            f"still has payments sum ({expected_paid}) > total_amount ({inv.total_amount}); "
                            f"inspect linked Payment rows manually (or pass --deduplicate-references)."
                        )
                    )

        return stats

    def _deduplicate_payments(self, schema_name: str, *, apply: bool) -> int:
        grouped = defaultdict(list)
        payments = (
            Payment.objects
            .filter(invoice__isnull=False)
            .exclude(reference="")
            .exclude(reference__startswith="PAY-")
            .order_by("id")
        )
        for pmt in payments:
            grouped[(pmt.invoice_id, pmt.amount, pmt.method, pmt.reference)].append(pmt)

        removed = 0
        for (invoice_id, amount, method, ref), rows in grouped.items():
            if len(rows) <= 1:
                continue
            extras = rows[1:]
            self.stdout.write(
                f"[{schema_name}] Invoice #{invoice_id}: duplicate {method} payment "
                f"ref={ref!r} amount={amount} — removing {len(extras)} extra row(s): "
                f"{[p.id for p in extras]}"
            )
            if apply:
                with transaction.atomic():
                    Payment.objects.filter(id__in=[p.id for p in extras]).delete()
            removed += len(extras)
        return removed

    def handle(self, *args, **options):
        apply = options["apply"]
        dedup_refs = options["deduplicate_references"]
        schemas = self._resolve_schemas(options)

        totals = {
            "duplicate_payments_removed": 0,
            "amount_received_cleared": 0,
            "invoices_recalculated": 0,
            "still_overpaid": 0,
        }
        for schema_name in schemas:
            res = self._process_schema(schema_name, apply=apply, dedup_refs=dedup_refs)
            for key, val in res.items():
                totals[key] += val

        mode = "APPLIED" if apply else "DRY RUN"
        self.stdout.write(
            self.style.SUCCESS(
                f"[{mode}] schemas={len(schemas)}, "
                f"amount_received_cleared={totals['amount_received_cleared']}, "
                f"invoices_recalculated={totals['invoices_recalculated']}, "
                f"duplicate_payments_removed={totals['duplicate_payments_removed']}, "
                f"still_overpaid={totals['still_overpaid']}"
            )
        )
