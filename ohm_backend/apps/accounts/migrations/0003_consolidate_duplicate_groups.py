from collections import defaultdict

from django.db import migrations, transaction

from apps.accounts.constants import normalize_role_name


def consolidate_groups(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    User = apps.get_model("accounts", "User")

    groups = list(Group.objects.order_by("id"))
    buckets = defaultdict(list)
    canonical_for_bucket = {}

    for group in groups:
        normalized = normalize_role_name(group.name)
        key = normalized.lower()
        buckets[key].append(group)
        if key not in canonical_for_bucket:
            canonical_for_bucket[key] = normalized

    with transaction.atomic():
        for key, bucket in buckets.items():
            target_name = canonical_for_bucket[key]
            sorted_bucket = sorted(
                bucket,
                key=lambda g: (
                    0 if g.name == target_name else (1 if g.name.lower() == target_name.lower() else 2),
                    g.pk,
                ),
            )
            primary = sorted_bucket[0]
            for dup in sorted_bucket[1:]:
                perm_ids = list(dup.permissions.values_list("pk", flat=True))
                if perm_ids:
                    primary.permissions.add(*perm_ids)
                for user in User.objects.filter(groups=dup):
                    user.groups.add(primary)
                dup.delete()
            if primary.name != target_name:
                primary.name = target_name
                primary.save(update_fields=["name"])


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0002_remove_passwordresettoken"),
    ]

    operations = [
        migrations.RunPython(consolidate_groups, migrations.RunPython.noop),
    ]
