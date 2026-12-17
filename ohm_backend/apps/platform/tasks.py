import logging

from celery import Task, current_app, shared_task
from django.conf import settings
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context
from dns.exception import Timeout
from dns.resolver import NXDOMAIN, NoAnswer, NoNameservers, Resolver
from .utils import send_tenant_welcome_email

logger = logging.getLogger(__name__)


class TenantTask(Task):
    """Base for tenant-scoped tasks: call with kwargs={'schema_name': ...}; runs inside that schema."""

    abstract = True
    typing = False

    def apply_async(self, args=None, kwargs=None, *vargs, **options):
        # Task.typing is disabled so Celery's default __header__ check does not
        # reject the wrapper's schema_name kwarg; still validate the remaining
        # task arguments against __header__ when strict_typing is enabled.
        if self.app.strict_typing and hasattr(self, "__header__"):
            check_kwargs = {k: v for k, v in (kwargs or {}).items() if k != "schema_name"}
            self.__header__(*(args or ()), **check_kwargs)
        return super().apply_async(args, kwargs, *vargs, **options)

    def __call__(self, *args, **kwargs):
        remaining_kwargs = dict(kwargs)
        schema = remaining_kwargs.pop("schema_name", None)
        if not schema:
            raise ValueError("Tenant tasks require a schema_name kwarg")
        with schema_context(schema):
            # When invoked by Celery's tracer, request_stack already holds the
            # task request (with schema_name intact for retries); calling
            # super().__call__ would push a new Context without schema_name.
            if not self.request.called_directly:
                return self.run(*args, **remaining_kwargs)
            return super().__call__(*args, **remaining_kwargs)


@shared_task
def fanout(task_name):
    """Beat helper: run a TenantTask once per active tenant."""
    from .models import Tenant

    with schema_context(get_public_schema_name()):
        schemas = list(
            Tenant.objects.filter(status=Tenant.Status.ACTIVE)
            .exclude(schema_name=get_public_schema_name())
            .values_list("schema_name", flat=True)
        )
    for schema in schemas:
        current_app.send_task(task_name, kwargs={"schema_name": schema})


def _txt_values(name):
    resolver = Resolver()
    resolver.lifetime = 3.0
    try:
        answers = resolver.resolve(name, "TXT")
    except (NXDOMAIN, NoAnswer, NoNameservers, Timeout):
        return set()
    return {b"".join(r.strings).decode() for r in answers}

@shared_task
def provision_tenant_task(request_id):
    from .models import TenantProvisioning
    from .services import provision_tenant
    provision_tenant(TenantProvisioning.objects.get(pk=request_id))

@shared_task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=5)
def send_tenant_welcome_email_task(self, request_id):
    from .models import TenantProvisioning

    with schema_context(get_public_schema_name()):
        p = TenantProvisioning.objects.select_related("tenant").get(pk=request_id)
        if p.welcome_email_sent_at or p.status != TenantProvisioning.Status.PROVISIONED:
            return
        send_tenant_welcome_email(p, p.tenant)
        # Also send to co-owners who aren't the primary applicant.
        for email in (p.co_owner_emails or []):
            email = email.strip().lower()
            if email and email != (p.primary_email or "").lower():
                send_tenant_welcome_email(p, p.tenant, recipient_email=email)
        for email in (p.ops_admin_emails or []):
            email = email.strip().lower()
            if email and email not in {(p.primary_email or "").lower(), *(e.strip().lower() for e in (p.co_owner_emails or []))}:
                send_tenant_welcome_email(p, p.tenant, recipient_email=email)
        TenantProvisioning.objects.filter(pk=p.pk).update(welcome_email_sent_at=timezone.now())

@shared_task
def verify_pending_domains():
    """Mark custom domains verified once their TXT record proves ownership."""
    from .models import Domain

    base = getattr(settings, "TENANT_BASE_DOMAIN", "o-hm.com")
    with schema_context(get_public_schema_name()):
        pending = (
            Domain.objects.filter(verified=False)
            .exclude(domain=base)
            .exclude(domain__endswith=f".{base}")
        )
        for d in pending:
            if d.verification_token in _txt_values(f"{settings.DOMAIN_VERIFY_PREFIX}.{d.domain}"):
                d.verified = True
                d.verified_at = timezone.now()
                d.save(update_fields=["verified", "verified_at"])
                logger.info("Verified domain %s", d.domain)

@shared_task
def expire_sent_quotes():
    """Expire sent prospect quotes after their validity date."""
    from .models import Quote, QuoteEvent
    with schema_context(get_public_schema_name()):
        # valid_days varies per quote, so compare sent quotes in Python.
        ids = [q.pk for q in Quote.objects.filter(status=Quote.Status.SENT) if q.valid_until < timezone.localdate()]
        if ids:
            Quote.objects.filter(pk__in=ids).update(status=Quote.Status.EXPIRED)
            QuoteEvent.objects.bulk_create([QuoteEvent(quote_id=pk, kind="expired", detail="Validity period elapsed") for pk in ids])
        return len(ids)


@shared_task
def mark_overdue_invoices_task():
    from .services import mark_overdue_invoices
    with schema_context(get_public_schema_name()):
        return mark_overdue_invoices()
