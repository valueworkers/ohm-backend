class RootAdminThrottleExemptMixin:
    """Keep platform root administration available during tenant traffic spikes."""

    def get_throttles(self):
        user = getattr(self.request, "user", None)
        if user and user.is_authenticated and (user.is_superuser or user.is_staff):
            return []
        return super().get_throttles()
