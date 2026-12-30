from django.db import migrations


def seed_venue_stock(apps, schema_editor):
    Resource = apps.get_model("catalog", "Resource")
    Variant = apps.get_model("catalog", "ResourceVariant")
    Stock = apps.get_model("catalog", "VenueStock")
    db = schema_editor.connection.alias
    for resource in Resource.objects.using(db).exclude(venue_id=None).iterator():
        variants = list(
            Variant.objects.using(db).filter(resource_id=resource.pk).exclude(option_values={})
        )
        for item in variants or [resource]:
            if item.available_quantity > item.total_quantity:
                raise ValueError(
                    f"Invalid legacy stock for resource {resource.pk}: available exceeds total."
                )
            Stock.objects.using(db).create(
                resource_id=resource.pk,
                venue_id=resource.venue_id,
                variant_id=item.pk if variants else None,
                physical_quantity=item.total_quantity,
                allocated_quantity=item.total_quantity - item.available_quantity,
            )


class Migration(migrations.Migration):
    dependencies = [("catalog", "0007_venuestock")]
    operations = [migrations.RunPython(seed_venue_stock, migrations.RunPython.noop)]
