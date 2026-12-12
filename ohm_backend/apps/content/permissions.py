from rest_framework.permissions import BasePermission, SAFE_METHODS
from apps.accounts.permissions import is_admin_or_manager, is_root_user, is_superadmin


class IsSuperUserOrOwnerOrReadOnly(BasePermission):
    """
    Admins, root users, and managers have full access.
    All other users: read-only.
    """
    def has_permission(self, request, view):
        if request.user and (is_superadmin(request.user) or is_root_user(request.user)):
            return True
        if request.method in SAFE_METHODS:
            return True
        return is_admin_or_manager(request.user)
