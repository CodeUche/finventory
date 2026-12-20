import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name="mobile.cleanup_mobile_sessions")
def cleanup_mobile_sessions_task():
    """Daily: phone retention rules. Touches only the two phone tables."""
    from .cleanup import cleanup_mobile_sessions

    result = cleanup_mobile_sessions()
    if result["refresh_rows"] or result["sessions"]:
        logger.info("Phone cleanup removed %s", result)
    return result


@shared_task(name="mobile.finalize_account_deletions")
def finalize_account_deletions_task():
    """Daily: anonymise people whose 30-day deletion wait is over. Business records are not touched."""
    from .account import finalize_due_deletions

    count = finalize_due_deletions()
    if count:
        logger.info("Anonymised %s accounts after the 30-day wait", count)
    return count
