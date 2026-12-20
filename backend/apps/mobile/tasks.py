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


@shared_task(name="mobile.send_account_email")
def send_account_email_task(to: str, subject: str, text: str):
    """Send one plain email for the phone account flows (reset code, deletion code, deletion notice)."""
    from django.conf import settings
    from django.core.mail import send_mail

    try:
        send_mail(subject, text, getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@auditytechnologies.com"),
                  [to], fail_silently=False)
    except Exception:
        logger.error("phone account email failed", exc_info=True)


def enqueue_email(to: str, subject: str, text: str) -> None:
    """Queue the mail so the request does not wait for the mail server. If the queue is down, send
    from a short background thread instead, so the caller still never waits and never sees a failure."""
    import threading

    try:
        send_account_email_task.delay(to, subject, text)
    except Exception:
        logger.warning("mail queue unavailable, sending from a thread", exc_info=True)
        threading.Thread(target=send_account_email_task, args=(to, subject, text), daemon=True).start()
