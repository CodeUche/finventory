"""
Retention for the two phone tables (server_design.md 3.6). No business data is touched.

  * refresh pass rows: deleted one day after they expire (an expired pass is refused either way)
  * sessions that ended (revoked, or past their 30 days): deleted 90 days after the end
"""

from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from apps.core.tenant_context import organisation_context

from .models import MobileDailyTotal, MobileRefreshToken, MobileSession

_BATCH = 1000


def _delete_in_batches(queryset) -> int:
    removed = 0
    while True:
        ids = list(queryset.values_list("pk", flat=True)[:_BATCH])
        if not ids:
            return removed
        removed += queryset.model.objects.filter(pk__in=ids).delete()[0]


def cleanup_mobile_sessions(now=None) -> dict:
    now = now or timezone.now()
    tokens_cut = now - timedelta(days=1)
    sessions_cut = now - timedelta(days=settings.MOBILE_REVOKED_SESSION_KEEP_DAYS)

    tokens_removed = _delete_in_batches(MobileRefreshToken.objects.filter(expires_at__lt=tokens_cut))
    ended = Q(state=MobileSession.State.REVOKED, revoked_at__lt=sessions_cut) | Q(
        state=MobileSession.State.ACTIVE, absolute_expires_at__lt=sessions_cut,
    )
    sessions_removed = _delete_in_batches(MobileSession.objects.filter(ended))

    return {"refresh_rows": tokens_removed, "sessions": sessions_removed,
            "daily_totals": _delete_old_daily_totals(now)}


def _delete_old_daily_totals(now) -> int:
    """Daily cap rows older than the keep window. The table is under row-level security, so each
    business is cleaned inside its own business context (no context would match no rows)."""
    from apps.tenancy.models import Organisation

    cut_day = (now - timedelta(days=settings.MOBILE_REVOKED_SESSION_KEEP_DAYS)).date()
    removed = 0
    for org_id in Organisation.objects.values_list("pk", flat=True).iterator():
        with organisation_context(org_id):
            removed += _delete_in_batches(MobileDailyTotal.objects.filter(organisation_id=org_id, day__lt=cut_day))
    return removed
