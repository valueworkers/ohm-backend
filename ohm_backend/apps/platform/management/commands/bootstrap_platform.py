"""
apps/platform/management/commands/bootstrap_platform.py

One-shot initial setup for the O-hm platform (idempotent, safe to re-run):
  1. Public (control-plane) tenant + root domains
  2. Django Groups: "Super Admin" (all perms), "Tenant Admin", "Ops Admin",
     "Venue Admin", "Service Admin", "Resource Admin", "Staff",
     "Customer" (see ROLE_SPECS)
  3. Default Trial plan
  4. Super Admin user + PlatformAdmin profile
  5. "Super Admin" group assigned to the Super Admin

python manage.py bootstrap_platform --email admin@ohm.com --password '<strong-password>' \
    --first-name Pankaj --last-name Shinde --mobile-number <number>

--password is only needed when the user is being created, or with --reset-password.

Optional: only generate groups (no tenant, domains, plans, or users created)
  --groups-only

Optional: also seed groups inside tenant schemas
  --all-tenants            every existing tenant schema
  --schema acme            specific tenant schema (repeatable)
Run after `migrate_schemas` (Permission rows are created on post_migrate).
"""
from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, get_tenant_model, schema_context

from apps.accounts.constants import (
    ROLE_CUSTOMER,
    ROLE_OPS_ADMIN,
    ROLE_RESOURCE_ADMIN,
    ROLE_SERVICE_ADMIN,
    ROLE_STAFF,
    ROLE_SUPER_ADMIN,
    ROLE_TENANT_ADMIN,
    ROLE_VENUE_ADMIN,
    consolidate_duplicate_groups_in_schema,
    get_or_create_group_ci,
)
from apps.accounts.models import User
from apps.accounts.services import AccountsService
from apps.platform.models import Domain, Feature, PlatformAdmin, Plan, Tenant

DEFAULT_HOSTS = ["o-hm.com", "admin.o-hm.com", "api.o-hm.com"]

SYSTEM_APPS = ["admin", "auth", "contenttypes", "sessions"]

# Each group has a name and, per schema scope, a list of permission rules.
# A group gets the UNION of its rules. {} = every permission.
# Rule keys: apps, models, exclude_apps, prefixes.
# Row-level scoping (own branch / own records) must be enforced in the APIs.

ROLE_SPECS = [
    {
        "name": ROLE_SUPER_ADMIN,
        "permissions": {
            "public": [{}],
            "tenant": [
                {"exclude_apps": SYSTEM_APPS + ["tenants"]},
                {"apps": ["auth"], "models": ["group"]},
                {"apps": ["auth"], "models": ["permission"], "prefixes": ["view_"]},
            ],
        },
    },
    # The tenant owner has "Tenant Admin" in public (own tenant view) and
    # "Tenant Admin" / "Super Admin" in their own tenant schema.
    {
        "name": ROLE_TENANT_ADMIN,
        "permissions": {
            # "Own data only" MUST be enforced in the APIs (querysets filtered to
            # request.user / their tenant). These perms alone are not row-level.
            "public": [
                {"apps": ["tenants"], "prefixes": ["view_"]},
                {"apps": ["accounts"], "models": ["user"], "prefixes": ["view_", "change_"]},
            ],
            "tenant": [
                {"exclude_apps": SYSTEM_APPS + ["tenants"]},
                {"apps": ["auth"], "models": ["group"]},
                {"apps": ["auth"], "models": ["permission"], "prefixes": ["view_"]},
            ],
        },
    },
    # Keep built-in workflow groups in the seed catalogue so runtime code can
    # assign their canonical names without creating duplicate groups.
    {
        "name": ROLE_CUSTOMER,
        # Own-record access is enforced by the APIs; Django model permissions
        # cannot express row ownership. Never grant blanket add_/change_/delete_
        # on accounts or billing.
        "permissions": {"tenant": [
            {
                "apps": ["accounts"],
                "models": ["user"],
                "prefixes": ["view_", "change_"],
            },
            {
                "apps": ["accounts"],
                "models": ["userdocument", "userdocumentfile"],
                "prefixes": ["view_", "add_", "change_", "delete_"],
            },
            {
                "apps": ["billing"],
                "models": ["patient", "primaryorder"],
                "prefixes": ["view_", "add_", "change_"],
            },
            {
                "apps": ["billing"],
                "models": ["secondaryorder", "ternaryorder", "invoice", "invoiceitem"],
                "prefixes": ["view_"],
            },
            {
                "apps": ["billing"],
                "models": ["payment"],
                "prefixes": ["view_", "add_"],
            },
            {
                "apps": ["billing"],
                "models": ["patientdocument", "patientdocumentfile"],
                "prefixes": ["view_", "add_", "change_", "delete_"],
            },
        ]},
    },
    {
        "name": ROLE_OPS_ADMIN,
        "permissions": {
            "public": [
                {"exclude_apps": SYSTEM_APPS},
                {"apps": ["auth"], "models": ["group"]},
                {"apps": ["auth"], "models": ["permission"], "prefixes": ["view_"]},
            ],
            "tenant": [{"apps": ["accounts", "billing"]}],
        },
    },
    {
        "name": ROLE_VENUE_ADMIN,
        "permissions": {"tenant": [
            {"apps": ["catalog"], "prefixes": ["view_"]},
            {"apps": ["catalog"], "models": ["venue", "photos"]},
        ]},
    },
    {
        "name": ROLE_SERVICE_ADMIN,
        "permissions": {"tenant": [
            {"apps": ["catalog"], "prefixes": ["view_"]},
            {"apps": ["catalog"], "models": ["service", "photos"]},
        ]},
    },
    {
        "name": ROLE_RESOURCE_ADMIN,
        "permissions": {"tenant": [
            {"apps": ["catalog"], "prefixes": ["view_"]},
            {"apps": ["catalog"], "models": ["resource", "resourcevariant", "photos"]},
        ]},
    },
    {
        "name": ROLE_STAFF,
        "permissions": {"tenant": [
            {"apps": ["accounts"],
                "models": ["user", "employeeprofile", "shiftschedule"],
                "prefixes": ["view_"]},
            {"apps": ["accounts"], "models": ["userdocument", "userdocumentfile"],
                "prefixes": ["view_", "add_"]},
            {"apps": ["payroll"], "models": ["attendance"], "prefixes": ["view_", "add_"]},
            {"apps": ["payroll"],
                "models": ["attendancestatus", "salaryreport", "salarytransaction"],
                "prefixes": ["view_"]},
        ]},
    },
]

# Trial plan matches apps.platform.models.Plan (code, name, description, max_employees,
# max_branches, is_active). null limit = unlimited. Plan has no price/duration fields:
# the trial length lives on Subscription.trial_ends_at, so use TRIAL_DAYS when subscribing a tenant.
TRIAL_DAYS = 14
TRIAL_PLANS = [
    {
        "name": "Trial",
        "description": f"Free {TRIAL_DAYS}-day trial for newly onboarded tenants.",
        "max_employees": 5,
        "max_branches": 1,
        "is_active": True,
    },
]


def permission_ids(rules):
    ids = set()
    for rule in rules:
        qs = Permission.objects.all()
        if rule.get("apps"):
            qs = qs.filter(content_type__app_label__in=rule["apps"])
        if rule.get("models"):
            qs = qs.filter(content_type__model__in=rule["models"])
        if rule.get("exclude_apps"):
            qs = qs.exclude(content_type__app_label__in=rule["exclude_apps"])
        if rule.get("prefixes"):
            q = Q()
            for p in rule["prefixes"]:
                q |= Q(codename__startswith=p)
            qs = qs.filter(q)
        ids.update(qs.values_list("pk", flat=True))
    return ids


def unknown_app_labels():
    """App labels referenced in ROLE_SPECS that are not installed (they match nothing)."""
    installed = {config.label for config in django_apps.get_app_configs()}
    referenced = {
        label
        for spec in ROLE_SPECS
        for rules in spec["permissions"].values()
        for rule in rules
        for label in rule.get("apps", [])
    }
    return sorted(referenced - installed)


class Command(BaseCommand):
    help = (
        "Initial platform setup: public tenant + domains, groups, Trial plan, "
        "Super Admin user. Idempotent. Use --groups-only to only generate groups."
    )

    def add_arguments(self, parser):
        parser.add_argument("--groups-only", action="store_true",
                            help="Only seed groups; no tenants, domains, plans, or users.")
        parser.add_argument("--email", default=None,
                            help="Platform super admin email (required unless --groups-only).")
        parser.add_argument("--password", default=None,
                            help="Required when creating the user or with --reset-password.")
        parser.add_argument("--first-name", default=None)
        parser.add_argument("--last-name", default=None)
        parser.add_argument("--mobile-number", default=None)
        parser.add_argument("--title", default=None,
                            help="PlatformAdmin title (new profiles default to 'Super Admin').")
        parser.add_argument("--reset-password", action="store_true",
                            help="Set the password even if the user already exists.")
        parser.add_argument("--all-tenants", action="store_true",
                            help="Also seed groups in every tenant schema.")
        parser.add_argument("--schema", action="append", default=[],
                            help="Also seed groups in this tenant schema (repeatable).")

    # ------------------------------------------------------------------ helpers
    def _hosts(self):
        configured = [
            *getattr(settings, "ROOT_HOSTS", []),
            getattr(settings, "PLATFORM_HOST", None),
            *getattr(settings, "API_HOSTS", []),
        ]
        hosts = []
        for host in [*DEFAULT_HOSTS, *configured]:
            # django-tenants matches on hostname only: drop ports and leading dots.
            host = (host or "").strip().lower().split(":")[0].lstrip(".")
            if host and host != "*":
                hosts.append(host)
        return list(dict.fromkeys(hosts))  # de-dupe, keep order

    def seed_roles(self, scope):
        """Consolidate duplicates, then create/sync Groups for the current schema ('public' or 'tenant' scope)."""
        consolidate_duplicate_groups_in_schema()
        seen = set()
        for spec in ROLE_SPECS:
            key = spec["name"].lower()
            if key in seen:
                continue
            seen.add(key)
            rules = spec["permissions"].get(scope)
            if rules is None:
                continue
            ids = permission_ids(rules)

            group, _ = get_or_create_group_ci(spec["name"])
            group.permissions.set(ids)

            self.stdout.write(f"  [{scope}] {group.name}: {len(ids)} permissions")

    def _seed_plans(self):
        care_feature, _ = Feature.objects.update_or_create(
            code="care",
            defaults={
                "name": "Care Product Module",
                "description": "Patient care plans, clinical orders, and staff attendance",
                "is_active": True,
            },
        )
        medicare_feature, _ = Feature.objects.update_or_create(
            code="medicare",
            defaults={
                "name": "Medicare Product Module (Alias)",
                "description": "Legacy alias for Care product module",
                "is_active": True,
            },
        )
        for data in TRIAL_PLANS:
            data = dict(data)
            plan, created = Plan.objects.update_or_create(
                code=data.pop("code"), defaults=data
            )
            plan.features.add(care_feature, medicare_feature)
            self.stdout.write(f"  Plan '{plan}' {'created' if created else 'updated'}")

    def _ensure_admin_user(self, email, opts):
        user = User.objects.filter(email__iexact=email).first()

        if user is None:
            if not opts["password"]:
                raise CommandError("--password is required to create the super admin.")
            user = User.objects.create_superuser(
                email=email,
                password=opts["password"],
                first_name=opts["first_name"] or "Platform",
                last_name=opts["last_name"] or "Admin",
                mobile_number=opts["mobile_number"] or None,
            )
            return user, True

        if not user.is_superuser:
            self.stdout.write(self.style.WARNING(
                f"Existing user {user.email} is being promoted to super admin."
            ))

        changed = []
        for field in ("first_name", "last_name", "mobile_number"):
            if opts[field]:
                setattr(user, field, opts[field])
                changed.append(field)
        for flag in ("is_active", "is_staff", "is_superuser"):
            if not getattr(user, flag):
                setattr(user, flag, True)
                changed.append(flag)
        if opts["reset_password"]:
            if not opts["password"]:
                raise CommandError("--reset-password needs --password.")
            user.set_password(opts["password"])
            changed.append("password")
        if changed:
            user.save()
        return user, False

    # ------------------------------------------------------------------- main
    @transaction.atomic
    def handle(self, *args, **opts):
        public = get_public_schema_name()
        Tenant_ = get_tenant_model()

        for label in unknown_app_labels():
            self.stdout.write(self.style.WARNING(
                f"ROLE_SPECS references app '{label}', which is not installed."
            ))

        extra_schemas = []
        if opts["all_tenants"]:
            extra_schemas += list(
                Tenant_.objects.exclude(schema_name=public).values_list("schema_name", flat=True)
            )
        for name in opts["schema"]:
            if name == public:
                continue
            if not Tenant_.objects.filter(schema_name=name).exists():
                raise CommandError(f"Unknown tenant schema: {name}")
            extra_schemas.append(name)

        if opts["groups_only"]:
            with schema_context(public):
                self.stdout.write("Seeding groups (public)...")
                self.seed_roles("public")

            for schema in dict.fromkeys(extra_schemas):
                self.stdout.write(f"Seeding groups ({schema})...")
                with schema_context(schema):
                    self.seed_roles("tenant")

            self.stdout.write(self.style.SUCCESS("Groups seeded successfully."))
            return

        email = (opts["email"] or "").strip().lower()
        if not email:
            raise CommandError("--email is required unless --groups-only is specified.")

        hosts = self._hosts()
        now = timezone.now()

        with schema_context(public):
            # 1. Public tenant
            tenant, _ = Tenant.objects.get_or_create(
                schema_name=public,
                defaults={"name": "O-hm platform", "status": Tenant.Status.ACTIVE,
                          "contact_emails": {"primary": email}},
            )
            if tenant.status != Tenant.Status.ACTIVE:
                tenant.status = Tenant.Status.ACTIVE
                tenant.save(update_fields=["status"])

            # Domains (all verified, exactly one primary)
            has_primary = Domain.objects.filter(tenant=tenant, is_primary=True).exists()
            for host in hosts:
                domain, created = Domain.objects.get_or_create(
                    domain=host,
                    defaults={"tenant": tenant, "is_primary": not has_primary,
                              "verified": True, "verified_at": now},
                )
                if created:
                    has_primary = True
                    continue
                if domain.tenant_id != tenant.pk:
                    self.stdout.write(self.style.WARNING(
                        f"{host} already belongs to another tenant; skipped."
                    ))
                    continue
                if not domain.verified:
                    domain.verified = True
                    domain.verified_at = now
                    domain.save(update_fields=["verified", "verified_at"])

            # 2. Groups (public scope)
            self.stdout.write("Seeding groups (public)...")
            self.seed_roles("public")

            # 3. Default Trial plan
            self.stdout.write("Seeding plans...")
            self._seed_plans()

            # 4. Super Admin user
            user, created_user = self._ensure_admin_user(email, opts)

            profile, _ = PlatformAdmin.objects.get_or_create(
                user=user, defaults={"title": opts["title"] or "Super Admin"}
            )
            if opts["title"] and profile.title != opts["title"]:
                profile.title = opts["title"]
                profile.save(update_fields=["title"])

            # 5. Assign Super Admin group (platform-wide)
            super_group, _ = get_or_create_group_ci(ROLE_SUPER_ADMIN)
            user.groups.add(super_group)
            AccountsService.assign_all_permissions_to_superuser(user)

        # Ensure the superuser exists in tenant schemas (only the named ones if --schema).
        target_schemas = extra_schemas if opts["schema"] else list(
            Tenant_.objects.exclude(schema_name=public).values_list("schema_name", flat=True)
        )
        for schema in dict.fromkeys(target_schemas):
            with schema_context(schema):
                if schema in extra_schemas:
                    self.stdout.write(f"Seeding groups ({schema})...")
                    self.seed_roles("tenant")

                su = AccountsService.ensure_superuser(user)
                self.stdout.write(f"  [{schema}] Superuser '{su.email}' ensured in tenant schema.")

        self.stdout.write(self.style.SUCCESS(
            f"Platform ready on: {', '.join(hosts)}\n"
            f"Admin: {user.email} ({'created' if created_user else 'existing'}), "
            f"title: {profile.title}, group: {ROLE_SUPER_ADMIN}"
        ))
