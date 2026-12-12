"""Consolidate duplicate/legacy Django Groups across public and tenant schemas."""

from django.core.management.base import BaseCommand, CommandError
from django_tenants.utils import get_public_schema_name, get_tenant_model

from apps.accounts.services import AccountsService


class Command(BaseCommand):
    help = (
        "Consolidate case-insensitive and legacy alias Django Group duplicates across "
        "the public schema and tenant schemas without losing user assignments or permissions."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--schema",
            default=None,
            help="Target a single schema name (default: public and all tenant schemas).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report duplicate or non-canonical groups without modifying the database.",
        )

    def handle(self, *args, **options):
        schema = options["schema"]
        dry_run = options["dry_run"]

        if schema:
            public = get_public_schema_name()
            TenantModel = get_tenant_model()
            if schema != public and not TenantModel.objects.filter(schema_name=schema).exists():
                raise CommandError(f"Unknown schema: {schema}")

        results = AccountsService.consolidate_duplicate_groups(
            schema_name=schema, dry_run=dry_run
        )

        prefix = "[DRY RUN] " if dry_run else ""
        for schema_name, report in results.items():
            self.stdout.write(f"{prefix}Schema '{schema_name}':")
            for item in report["merged"]:
                removed_desc = ", ".join(f"{r['name']} (id={r['id']})" for r in item["removed"])
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  Merged [{removed_desc}] -> '{item['target']}' (kept id={item['kept_id']})"
                    )
                )
            for item in report["renamed"]:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  Renamed '{item['from']}' (id={item['id']}) -> '{item['to']}'"
                    )
                )
            if not report["merged"] and not report["renamed"]:
                self.stdout.write("  No duplicates or non-canonical group names found.")
