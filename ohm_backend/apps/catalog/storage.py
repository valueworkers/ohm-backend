from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible
from cloudinary_storage.storage import RawMediaCloudinaryStorage


@deconstructible
class TenantMediaCloudinaryStorage(RawMediaCloudinaryStorage):
    """Tenant-scoped Cloudinary uploads with compatibility for Vaishnavi asset IDs."""

    @staticmethod
    def _cloudinary_name(name):
        name = str(name)
        if name.startswith("media/entity_photos/"):
            return name
        if name.startswith("entity_photos/"):
            # Vaishnavi stored these Cloudinary raw assets under this prefix.
            return f"media/{name}"
        return None

    def url(self, name):
        cloudinary_name = self._cloudinary_name(name)
        if cloudinary_name is None:
            return FileSystemStorage().url(name)
        return super().url(cloudinary_name)

    def open(self, name, mode="rb"):
        if self._cloudinary_name(name) is None or str(name).startswith("entity_photos/"):
            return FileSystemStorage().open(name, mode)
        return super().open(name, mode)

    def delete(self, name):
        cloudinary_name = self._cloudinary_name(name)
        if cloudinary_name is None:
            return FileSystemStorage().delete(name)
        result = super().delete(cloudinary_name)
        if str(name).startswith("entity_photos/"):
            FileSystemStorage().delete(name)
        return result
