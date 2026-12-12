"""
Tenant context for code that runs OUTSIDE the HTTP request cycle.

Why this exists
---------------
``RLSMiddleware`` sets ``app.current_org_id`` on the PostgreSQL connection for
every HTTP request, which is what makes the Row Level Security policies in
``apps/core/migrations/0002_enable_rls.py`` resolve to the caller's tenant.

Celery workers never run that middleware.  A task therefore inherits the
SENTINEL org id (``00000000-...-0000``), which matches no row, so **every query
against an RLS-protected table silently returns zero rows** and every INSERT is
refused by the policy's WITH CHECK clause.  The task still logs success and
returns normally — the failure is completely silent.

That is not hypothetical: before this module existed, all 20 scheduled tasks
(overdue invoices, recurring invoices, depreciation, leave accrual, tax
obligations…) were no-ops in production for exactly this reason.

Use ``for_each_organisation`` for cross-tenant sweeps, and
``organisation_context`` when a task already knows which tenant it acts on.

    @shared_task(name="sales.mark_overdue_invoices")
    def mark_overdue_invoices():
        def _run(org):
            return Invoice.objects.filter(...).update(...)
        return for_each_organisation(_run, task_name="sales.mark_overdue_invoices")

Both helpers restore the SENTINEL afterwards.  Celery reuses connections across
tasks, so leaving a real org id behind would leak that tenant's context into
whatever task ran next on the same worker — a cross-tenant data bug far worse
than the one this module fixes.
"""

import functools
import inspect
import logging
from contextlib import contextmanager

from django.apps import apps as django_apps
from django.db import connection
from django.utils import timezone

from apps.core.middleware import SENTINEL, _set_org

logger = logging.getLogger(__name__)


@contextmanager
def organisation_context(organisation_id):
    """
    Bind the connection to ``organisation_id`` for the duration of the block.

    Restores the SENTINEL on exit, including when the body raises, so a failing
    task can never hand a live tenant context to the next task on this worker.

    No-ops safely on non-PostgreSQL backends (``_set_org`` guards on vendor),
    so it is inert under the SQLite test settings rather than raising.
    """
    _set_org(str(organisation_id))
    try:
        yield
    finally:
        _set_org(SENTINEL)


# ── Finding the tenant when all we have is a reference, token or id ──────────

# Mirrors core migration 0026 for SQLite (tests), which has no row-level
# security and no function: (model, key field, extra filters).
_LOOKUPS = {
    "gateway_provider": ("payments.PaymentGatewayConfig", "provider", {"is_active": True}),
    "payment_reference": ("subscriptions.PaymentHistory", "provider_payment_id", {}),
    "firs_submission": ("einvoicing.FirsSubmission", "submission_ref", {}),
    "telegram_code": ("connectors.ConnectorConnection", "pending_session_token",
                      {"connector_key": "telegram", "status": "pending"}),
    "api_key_prefix": ("integrations.OrganisationAPIKey", "key_prefix", {"is_active": True}),
    "invitation_email": ("tenancy.Invitation", "email", {"is_consumed": False, "is_rejected": False}),
    "gateway_secret": ("payments.PaymentGatewayConfig", "secret_key", {}),
    "invitation_token": ("tenancy.Invitation", "token", {}),
    "invoice": ("sales.Invoice", "pk", {}),
    "sale_return": ("sales.SaleReturn", "pk", {}),
    "payroll_run": ("payroll.PayrollRun", "pk", {}),
    # Core migration 0027: pass only the signed-in user's own partner profile id.
    "partner_links": ("tenancy.PartnerClientLink", "partner_id", {}),
    "partner_requests": ("tenancy.PartnerAccessRequest", "partner_id", {}),
    "partner_invite_token": ("tenancy.PartnerAccessRequest", "invite_token", {}),
}


def tenant_ids_for(kind: str, key) -> list:
    """The organisation ids (strings) that own ``key``. Nothing but ids comes back."""
    model_label, field, extra = _LOOKUPS[kind]  # an unknown kind is a bug
    key = str(key or "")
    if not key:
        return []
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            function = "app_partner_lookup" if kind.startswith("partner_") else "app_tenant_lookup"
            cursor.execute(f"SELECT public.{function}(%s, %s)", [kind, key])
            return [str(row[0]) for row in cursor.fetchall()]

    from django.core.exceptions import ValidationError

    if kind == "invitation_email":
        extra = {**extra, "expires_at__gte": timezone.now()}
        field = "email__iexact"
    try:
        model = django_apps.get_model(model_label)._base_manager
        if kind == "gateway_secret":
            from django.db.models import Q
            found = model.filter(Q(secret_key=key) | Q(webhook_secret=key))
        else:
            found = model.filter(**{field: key}, **extra)
        return sorted({str(i) for i in found.values_list("organisation_id", flat=True)})
    except (ValueError, ValidationError):
        return []  # not a well-formed id


@contextmanager
def bound_to(organisation_id):
    """Like ``organisation_context``, but puts back whatever was set before.

    For code that can run both on its own (a webhook, a worker) and inside a
    request that already has a tenant (a task run eagerly). ``None`` changes
    nothing, so an unknown reference stays untenanted and finds no rows.
    """
    if organisation_id is None or connection.vendor != "postgresql":
        yield
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('app.current_org_id', TRUE)")
        previous = cursor.fetchone()[0] or SENTINEL
    _set_org(str(organisation_id))
    try:
        yield
    finally:
        _set_org(previous)


@contextmanager
def tenant_of(kind: str, key):
    """Bind to the organisation that owns ``key``, for the duration of the block."""
    ids = tenant_ids_for(kind, key)
    with bound_to(ids[0] if ids else None):
        yield


def runs_for_tenant(kind: str, argument: str):
    """Task decorator: bind to the tenant named (or owned) by one argument.

    Goes UNDER ``@shared_task``. The task's signature is unchanged, so messages
    already queued by the previous release still run. ``kind`` "organisation"
    means the argument is the organisation id itself.
    """
    def decorate(fn):
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            key = signature.bind(*args, **kwargs).arguments[argument]
            context = bound_to(key) if kind == "organisation" else tenant_of(kind, key)
            with context:
                return fn(*args, **kwargs)

        return wrapper

    return decorate


def for_each_organisation(fn, *, task_name="", queryset=None):
    """
    Run ``fn(organisation)`` once per active organisation, each inside that
    organisation's RLS context.  ``fn`` receives the ``Organisation`` instance,
    so call sites that need the object do not have to re-query for it.

    ``fn`` may return a count (or any value); returned ints are summed into the
    aggregate ``processed`` figure so converted tasks keep reporting a
    meaningful total.

    Failures are isolated per organisation: one tenant raising does not abort
    the sweep for the others.  This matters for a shared scheduler — a single
    malformed tenant record must not stop every other tenant's payroll accrual.

    ``tenancy_organisation`` deliberately has RLS disabled (see migrations 0007
    and 0008, the bootstrap tables), which is what makes enumerating tenants
    from a task possible at all.  If RLS is ever enabled on it, this function
    is the thing that breaks first and every sweep silently processes nothing —
    the test suite asserts the enumeration is non-empty for that reason.

    Returns ``{"organisations": int, "processed": int, "failed": int}``.
    """
    from apps.tenancy.models import Organisation

    if queryset is None:
        queryset = Organisation.objects.filter(is_active=True)

    # Materialise before the sweep: the queryset is evaluated with whatever org
    # context is current, and we are about to change that repeatedly.
    organisations = list(queryset)

    processed = 0
    failed = 0

    for org in organisations:
        try:
            with organisation_context(org.id):
                result = fn(org)
            if isinstance(result, int):
                processed += result
        except Exception as exc:
            failed += 1
            # Log and continue — one tenant's bad data must not stop the sweep.
            logger.exception(
                "%s failed for organisation %s: %s",
                task_name or fn.__name__, org.id, exc,
            )

    logger.info(
        "%s: swept %d organisation(s), processed=%d, failed=%d",
        task_name or fn.__name__, len(organisations), processed, failed,
    )
    return {"organisations": len(organisations), "processed": processed, "failed": failed}
