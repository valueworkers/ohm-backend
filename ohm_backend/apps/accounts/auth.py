import uuid

from django.db import connection
from django.db import transaction
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework.throttling import ScopedRateThrottle
from rest_framework_simplejwt.tokens import RefreshToken

from .models import UserSession


class TenantJWTAuthentication(JWTAuthentication):
    """JWT auth that only accepts tokens issued for the schema serving this request, or public superuser tokens."""

    def get_user(self, validated_token):
        token_schema = validated_token.get("schema")
        current_schema = connection.schema_name
        session_id = validated_token.get("sid")
        if not session_id:
            raise AuthenticationFailed("Session expired. Please sign in again.", code="session_missing")
        try:
            session_id = uuid.UUID(str(session_id))
        except (TypeError, ValueError):
            raise AuthenticationFailed("Session token is invalid.", code="session_invalid")

        if token_schema != current_schema:
            from django_tenants.utils import get_public_schema_name, schema_context
            public_schema = get_public_schema_name()
            if token_schema == public_schema:
                with schema_context(public_schema):
                    try:
                        public_user = super().get_user(validated_token)
                    except Exception:
                        raise AuthenticationFailed("Token is not valid for this tenant.", code="token_tenant_mismatch")
                    is_platform_admin = bool(
                        public_user
                        and (
                            public_user.is_superuser
                            or public_user.is_staff
                            or hasattr(public_user, "platform_admin_profile")
                        )
                    )
                    request = getattr(self, "_tenant_request", None)
                    tenant = getattr(request, "tenant", None)
                    is_tenant_owner = bool(
                        public_user and tenant and tenant.schema_name == current_schema
                        and tenant.owners.filter(pk=public_user.pk).exists()
                    )
                    if not (is_platform_admin or is_tenant_owner):
                        raise AuthenticationFailed("Token is not valid for this tenant.", code="token_tenant_mismatch")
                    session = UserSession.objects.filter(
                        pk=session_id, user_id=public_user.pk, revoked_at__isnull=True
                    ).first()
                    if not session:
                        raise AuthenticationFailed("Session has been revoked.", code="session_revoked")
                    self._touch_session(session)

                from apps.accounts.services import AccountsService
                if is_platform_admin:
                    return AccountsService.ensure_superuser(public_user)
                return AccountsService.ensure_tenant_admin(public_user, as_superuser=False)

            raise AuthenticationFailed("Token is not valid for this tenant.", code="token_tenant_mismatch")

        user = super().get_user(validated_token)
        session = UserSession.objects.filter(
            pk=session_id, user_id=user.pk, revoked_at__isnull=True
        ).first()
        if not session:
            raise AuthenticationFailed("Session has been revoked.", code="session_revoked")
        self._touch_session(session)
        return user

    def authenticate(self, request):
        # get_user() needs the routed tenant to validate public-schema owner tokens.
        self._tenant_request = request
        try:
            return super().authenticate(request)
        finally:
            self._tenant_request = None

    @staticmethod
    def _touch_session(session):
        """Record activity at most once per minute per session.

        Payroll dashboards issue several independent read requests at once.  A
        write on every authenticated request made those screens unnecessarily
        database-write bound, which can surface as upstream 429/overload
        responses under load.  Session revocation is still checked on every
        request; only this non-security activity timestamp is coalesced.
        """
        key = f"accounts:session-last-seen:{session.pk}"
        if cache.add(key, "1", timeout=60):
            session.last_seen_at = timezone.now()
            session.save(update_fields=["last_seen_at"])


# Avoid module-level import of TokenRefreshView here to prevent circular import
# with DRF setting DEFAULT_AUTHENTICATION_CLASSES resolving TenantJWTAuthentication.


class ScopedTokenRefreshSerializer(TokenRefreshSerializer):
    """Refresh only the current schema's latest, unrevoked session token (or public superuser token)."""

    def validate(self, attrs):
        try:
            refresh = RefreshToken(attrs["refresh"])
        except TokenError as exc:
            raise InvalidToken(str(exc))
        token_schema = refresh.get("schema")
        current_schema = connection.schema_name
        session_id = refresh.get("sid")
        if not session_id:
            raise InvalidToken("Session expired. Please sign in again.")
        try:
            session_id = uuid.UUID(str(session_id))
        except (TypeError, ValueError):
            raise InvalidToken("Session token is invalid.")

        from django_tenants.utils import get_public_schema_name, schema_context
        public_schema = get_public_schema_name()
        schema_to_check = current_schema

        if token_schema != current_schema:
            if token_schema == public_schema:
                with schema_context(public_schema):
                    from apps.accounts.models import User
                    pub_user = User.objects.filter(pk=refresh.get(api_settings.USER_ID_CLAIM)).first()
                    if pub_user and (
                        pub_user.is_superuser
                        or pub_user.is_staff
                        or hasattr(pub_user, "platform_admin_profile")
                    ):
                        schema_to_check = public_schema
            if schema_to_check != token_schema:
                raise InvalidToken("Refresh token does not belong to this workspace.")

        with schema_context(schema_to_check):
            with transaction.atomic():
                session = UserSession.objects.select_for_update().filter(
                    pk=session_id,
                    user_id=refresh.get(api_settings.USER_ID_CLAIM),
                    refresh_jti=refresh.get("jti"),
                    revoked_at__isnull=True,
                ).first()
                if not session:
                    raise InvalidToken("Refresh token has been revoked or replaced.")
                data = super().validate(attrs)
                if data.get("refresh"):
                    try:
                        rotated = RefreshToken(data["refresh"])
                    except TokenError as exc:
                        raise InvalidToken(str(exc))
                    session.refresh_jti = rotated.get("jti", "")
                session.last_seen_at = timezone.now()
                session.save(update_fields=["refresh_jti", "last_seen_at"])
                return data


class ScopedTokenRefreshView:
    @classmethod
    def as_view(cls, **initkwargs):
        from rest_framework_simplejwt.views import TokenRefreshView

        class _View(TokenRefreshView):
            serializer_class = ScopedTokenRefreshSerializer
            throttle_classes = [ScopedRateThrottle]
            throttle_scope = "refresh_token"

        return _View.as_view(**initkwargs)
