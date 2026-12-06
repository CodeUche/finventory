"""Celery tasks for the core app (registered in CELERY_BEAT_SCHEDULE)."""

import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

logger = logging.getLogger(__name__)

# Rows are deleted in slices so one run never holds a long lock on a big table.
_BATCH = 5000
# A record is only removed an hour after it expired, so a retry arriving right at the
# deadline still finds its saved answer.
_GRACE = timedelta(hours=1)


@shared_task(name="core.purge_expired_idempotency_records")
def purge_expired_idempotency_records():
    """Daily: delete idempotency records (saved answers to retried requests) that expired more than an
    hour ago. They are only useful for 24 hours; left alone the table grows forever. Returns how many
    were removed."""
    from apps.core.models import IdempotencyRecord

    cutoff = timezone.now() - _GRACE
    removed = 0
    while True:
        ids = list(IdempotencyRecord.objects.filter(expires_at__lt=cutoff).values_list("pk", flat=True)[:_BATCH])
        if not ids:
            break
        removed += IdempotencyRecord.objects.filter(pk__in=ids).delete()[0]
    if removed:
        logger.info("Purged %d expired idempotency records", removed)
    return removed
