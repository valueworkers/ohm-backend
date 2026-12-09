from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.bug_report.models import Feature, Integration, Module
from apps.bug_report.parser import load_modules_workbook


class Command(BaseCommand):
    help = "Load OHM_Modules.xlsx (modules, features, integrations) into the public schema. Safe to re-run."

    def add_arguments(self, parser):
        parser.add_argument("xlsx_path")
        parser.add_argument("--dry-run", action="store_true", help="Parse and report, write nothing")

    def handle(self, xlsx_path, dry_run=False, **opts):
        try:
            data = load_modules_workbook(xlsx_path)
        except (OSError, KeyError) as exc:
            raise CommandError(str(exc))

        for orphan in data["detail_rows_without_master"]:
            self.stderr.write(self.style.WARNING(f"Detail row has no Feature List match: {orphan}"))

        stats = {"modules": [0, 0], "features": [0, 0], "integrations": [0, 0]}  # [created, updated]
        with transaction.atomic():
            modules = {}
            for m in data["modules"]:
                obj, created = Module.objects.update_or_create(module_no=m["module_no"], defaults=m)
                modules[m["module_no"]] = obj
                stats["modules"][0 if created else 1] += 1

            for f in data["features"]:
                f = dict(f)
                module = modules.get(f.pop("module_no"))
                if module is None:
                    raise CommandError(f"Feature '{f['name']}' references a module missing from Module Overview")
                fid = f.pop("feature_id")
                if fid:
                    lookup = {"module": module, "feature_id": fid}
                else:  # the one ID-less row: match on name instead
                    lookup = {"module": module, "feature_id__isnull": True, "name": f["name"]}
                obj, created = Feature.objects.update_or_create(**lookup, defaults={**f, "feature_id": fid})
                stats["features"][0 if created else 1] += 1

            for i in data["integrations"]:
                i = dict(i)
                _, created = Integration.objects.update_or_create(name=i.pop("name"), defaults=i)
                stats["integrations"][0 if created else 1] += 1

            if dry_run:
                transaction.set_rollback(True)

        for k, (c, u) in stats.items():
            self.stdout.write(f"{k}: {c} created, {u} updated")
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing saved."))
