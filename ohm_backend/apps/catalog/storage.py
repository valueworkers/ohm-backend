from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible
from cloudinary_storage.storage import MediaCloudinaryStorage


@deconstructible
class TenantMediaCloudinaryStorage(MediaCloudinaryStorage):
    """Cloudinary for new assets, with local URL/read/delete support for legacy files."""

    @staticmethod
    def _is_cloudinary_name(name):
        return str(name).startswith("ohm/")

    def url(self, name):
        if not self._is_cloudinary_name(name):
            return FileSystemStorage().url(name)
        return super().url(name)

    def open(self, name, mode="rb"):
        if not self._is_cloudinary_name(name):
            return FileSystemStorage().open(name, mode)
        return super().open(name, mode)

    def delete(self, name):
        if not self._is_cloudinary_name(name):
            return FileSystemStorage().delete(name)
        return super().delete(name)
