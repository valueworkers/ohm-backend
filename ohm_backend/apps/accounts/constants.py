"""Canonical role / Django Group names and case-insensitive lookup & consolidation helpers."""

from __future__ import annotations

from collections import defaultdict

from django.db import IntegrityError, transaction
from django.db.models import Q

ROLE_TENANT_ADMIN = "Tenant Admin"
ROLE_SUPER_ADMIN = "Super Admin"
ROLE_OPS_ADMIN = "Ops Admin"
ROLE_VENUE_ADMIN = "Venue Admin"
ROLE_SERVICE_ADMIN = "Service Admin"
ROLE_RESOURCE_ADMIN = "Resource Admin"
ROLE_STAFF = "Staff"
ROLE_CUSTOMER = "Customer"

STANDARD_ROLE_NAMES = (
    ROLE_TENANT_ADMIN,
    ROLE_SUPER_ADMIN,
    ROLE_OPS_ADMIN,
    ROLE_VENUE_ADMIN,
    ROLE_SERVICE_ADMIN,
    ROLE_RESOURCE_ADMIN,
    ROLE_STAFF,
    ROLE_CUSTOMER,
)

STANDARD_ROLE_BY_LOWER = {name.lower(): name for name in STANDARD_ROLE_NAMES}

# Canonical role-to-group mapping (strictly standardized Title Case, no legacy aliases).
ROLE_GROUP_NAMES = {name: name for name in STANDARD_ROLE_NAMES}

MANAGED_ROLES = (ROLE_TENANT_ADMIN, ROLE_CUSTOMER)
BUILTIN_PROTECTED_GROUPS = frozenset({ROLE_SUPER_ADMIN, ROLE_TENANT_ADMIN})
EMPLOYEE_ROLE_NAMES = (
    ROLE_STAFF,
    ROLE_OPS_ADMIN,
    ROLE_VENUE_ADMIN,
    ROLE_SERVICE_ADMIN,
    ROLE_RESOURCE_ADMIN,
)
MANAGER_ROLE_NAMES = (
    ROLE_OPS_ADMIN,
    ROLE_VENUE_ADMIN,
    ROLE_SERVICE_ADMIN,
    ROLE_RESOURCE_ADMIN,
)
ADMIN_OR_MANAGER_ROLE_NAMES = (
    ROLE_TENANT_ADMIN,
    ROLE_SUPER_ADMIN,
    *MANAGER_ROLE_NAMES,
)


def deduplicate_names(names, *, case_insensitive: bool = True) -> list[str]:
    """Return unique strings preserving order; optionally deduplicate case-insensitively."""
    seen = set()
    result = []
    for item in names:
        if item is None:
            continue
        cleaned = str(item).strip()
        if not cleaned:
            continue
        key = cleaned.lower() if case_insensitive else cleaned
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result


def normalize_role_name(name: str) -> str:
    """Normalize whitespace and match standardized Title Case role names case-insensitively."""
    cleaned = " ".join(str(name or "").strip().split())
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    if lowered in STANDARD_ROLE_BY_LOWER:
        return STANDARD_ROLE_BY_LOWER[lowered]
    return cleaned


def canonical_group_name(role_name: str) -> str:
    """Return standardized Title Case Group name for a role name."""
    return normalize_role_name(role_name)


def build_group_name_q(*role_names: str, prefix: str = "groups__") -> Q:
    """Build a case-insensitive Q filter over deduplicated canonical group names."""
    canonical = deduplicate_names(normalize_role_name(r) for r in role_names if r)
    lookup = f"{prefix}name__iexact"
    q = Q()
    for name in canonical:
        q |= Q(**{lookup: name})
    return q


def find_group_ci(name: str):
    """Find an existing Django Group using case-insensitive matching (`name__iexact`)."""
    from django.contrib.auth.models import Group

    canonical = normalize_role_name(name)
    if not canonical:
        return None
    return Group.objects.filter(name__iexact=canonical).order_by("id").first()


@transaction.atomic
def consolidate_group_records(canonical_name: str, groups, *, dry_run: bool = False):
    """Merge duplicate Group rows into one canonical record without losing users or permissions."""
    groups = list(groups)
    if not groups:
        return None

    # Prefer a record already matching canonical_name exactly, then case-insensitive match, then lowest id.
    groups_sorted = sorted(
        groups,
        key=lambda g: (
            0 if g.name == canonical_name else (1 if g.name.lower() == canonical_name.lower() else 2),
            g.pk,
        ),
    )
    primary = groups_sorted[0]
    duplicates = groups_sorted[1:]

    if dry_run:
        return primary

    for dup in duplicates:
        perm_ids = list(dup.permissions.values_list("pk", flat=True))
        if perm_ids:
            primary.permissions.add(*perm_ids)
        user_ids = list(dup.user_set.values_list("pk", flat=True))
        if user_ids:
            primary.user_set.add(*user_ids)
        dup.delete()

    if primary.name != canonical_name:
        primary.name = canonical_name
        primary.save(update_fields=["name"])

    return primary


def get_or_create_group_ci(name: str):
    """Check for existing Django Groups using `name__iexact` and reuse/consolidate before creating."""
    from django.contrib.auth.models import Group

    cleaned = " ".join(str(name or "").strip().split())
    if not cleaned:
        raise ValueError("Group name cannot be blank.")
    canonical = normalize_role_name(cleaned)

    # Case-insensitive match on canonical name (consolidates if >1 exist)
    ci_matches = list(Group.objects.filter(name__iexact=canonical).order_by("id"))
    if ci_matches:
        is_known = canonical.lower() in STANDARD_ROLE_BY_LOWER
        target_name = canonical if is_known else ci_matches[0].name
        if len(ci_matches) > 1 or (is_known and ci_matches[0].name != canonical):
            primary = consolidate_group_records(target_name, ci_matches)
            return primary, False
        return ci_matches[0], False

    # No matching group exists -> create atomically with IntegrityError guard
    try:
        with transaction.atomic():
            return Group.objects.create(name=canonical), True
    except IntegrityError:
        existing = Group.objects.filter(name__iexact=canonical).order_by("id").first()
        if existing:
            return existing, False
        raise


def consolidate_duplicate_groups_in_schema(*, dry_run: bool = False) -> dict:
    """Consolidate all case-insensitive and legacy alias Group duplicates in the active schema.

    Preserves every user assignment and permission on the consolidated Group record.
    """
    from django.contrib.auth.models import Group

    groups = list(Group.objects.prefetch_related("permissions", "user_set").order_by("id"))
    buckets: dict[str, list[Group]] = defaultdict(list)
    canonical_for_bucket: dict[str, str] = {}

    for group in groups:
        normalized = normalize_role_name(group.name)
        key = normalized.lower()
        buckets[key].append(group)
        if key not in canonical_for_bucket:
            canonical_for_bucket[key] = normalized

    merged = []
    renamed = []

    for key, bucket in buckets.items():
        target_name = canonical_for_bucket[key]
        if len(bucket) > 1:
            sorted_bucket = sorted(
                bucket,
                key=lambda g: (
                    0 if g.name == target_name else (1 if g.name.lower() == target_name.lower() else 2),
                    g.pk,
                ),
            )
            primary = sorted_bucket[0]
            dups = sorted_bucket[1:]
            merged.append({
                "target": target_name,
                "kept_id": primary.pk,
                "kept_name": primary.name,
                "removed": [{"id": d.pk, "name": d.name} for d in dups],
            })
            consolidate_group_records(target_name, sorted_bucket, dry_run=dry_run)
        elif bucket[0].name != target_name:
            only = bucket[0]
            renamed.append({
                "id": only.pk,
                "from": only.name,
                "to": target_name,
            })
            if not dry_run:
                only.name = target_name
                only.save(update_fields=["name"])

    return {
        "merged": merged,
        "renamed": renamed,
        "total_groups_after": len(buckets),
    }
