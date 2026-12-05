import apps.catalog.models
import apps.catalog.storage
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("catalog", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="photos",
            name="image",
            field=models.ImageField(
                storage=apps.catalog.storage.TenantMediaCloudinaryStorage(),
                upload_to=apps.catalog.models.tenant_photo_upload_to,
            ),
        ),
    ]
