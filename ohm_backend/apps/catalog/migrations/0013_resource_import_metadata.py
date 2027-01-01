from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("catalog", "0012_remove_resource_venue")]

    operations = [
        migrations.AddField(
            model_name="resource", name="external_handle",
            field=models.CharField(max_length=200, unique=True, null=True, blank=True),
        ),
        migrations.AddField(
            model_name="resource", name="import_metadata",
            field=models.JSONField(default=dict, blank=True),
        ),
    ]
