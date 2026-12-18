"""
Retention for the two phone tables (server_design.md 3.6). No business data is touched.

  * refresh pass rows: deleted one day after they expire (an expired pass is refused either way)
  * sessions that ended (revoked, or past their 30 days): deleted 90 days after the end
"""

from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .models import MobileRefreshToken, MobileSession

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
    return {"refresh_rows": tokens_removed, "sessions": sessions_removed}
