from django.db import connection
from django_tenants.utils import get_public_schema_name
from rest_framework.permissions import BasePermission, DjangoModelPermissions

from apps.accounts.constants import ROLE_CUSTOMER


def is_customer_only(user) -> bool:
    """Return True when an authenticated non-superuser belongs solely to the Customer group."""
    if not (user and user.is_authenticated):
        return False
    if user.is_superuser or user.is_staff:
        return False
    return (
        user.groups.filter(name__iexact=ROLE_CUSTOMER).exists()
        and not user.groups.exclude(name__iexact=ROLE_CUSTOMER).exists()
    )


class DenyCustomerAccess(BasePermission):
    """Deny access to users scoped exclusively to the Customer group."""

    message = "Customers do not have permission to access this resource."

    def has_permission(self, request, view):
        return not is_customer_only(request.user)


class DynamicModelPermissions(DjangoModelPermissions):
    """Apply Django's built-in model permissions matching the HTTP method and view model.

    Safe methods require ``view_<model>``; writes require their matching
    ``add/change/delete_<model>`` permission resolved through Django's
    built-in permission backend (``user.has_perms``).
    """

    perms_map = {
        "GET": ["%(app_label)s.view_%(model_name)s"],
        "OPTIONS": [],
        "HEAD": ["%(app_label)s.view_%(model_name)s"],
        "POST": ["%(app_label)s.add_%(model_name)s"],
        "PUT": ["%(app_label)s.change_%(model_name)s"],
        "PATCH": ["%(app_label)s.change_%(model_name)s"],
        "DELETE": ["%(app_label)s.delete_%(model_name)s"],
    }

    def _get_model(self, view):
        if hasattr(view, "get_permission_model"):
            model = view.get_permission_model()
            if model is not None:
                return model
        permission_model = getattr(view, "permission_model", None)
        if permission_model is not None:
            return permission_model
        return self._queryset(view).model

    def has_permission(self, request, view):
        if getattr(view, "_ignore_model_permissions", False):
            return True

        if not request.user or (
            not request.user.is_authenticated and self.authenticated_users_only
        ):
            return False

        model_cls = self._get_model(view)
        perms = self.get_required_permissions(request.method, model_cls)
        return request.user.has_perms(perms)


class IsTenantSchema(BasePermission):
    """Allow an endpoint only when the request is routed to a tenant schema."""

    message = "This endpoint is only available inside a tenant workspace."

    def has_permission(self, request, view):
        return connection.schema_name != get_public_schema_name()


class IsPublicSchema(BasePermission):
    """Allow an endpoint only when the request is routed to the public schema."""

    message = "This endpoint is only available in the public platform schema."

    def has_permission(self, request, view):
        return connection.schema_name == get_public_schema_name()
