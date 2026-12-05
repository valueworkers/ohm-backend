import apps.content.models
import cloudinary.models
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("content", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="video",
            name="video_file",
            field=cloudinary.models.CloudinaryField(
                blank=True,
                folder=apps.content.models.cloudinary_video_folder,
                max_length=255,
                null=True,
                resource_type="video",
            ),
        ),
    ]
