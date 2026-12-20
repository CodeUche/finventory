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
