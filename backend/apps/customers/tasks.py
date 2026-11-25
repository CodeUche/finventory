"""Celery tasks for the customers app (registered in CELERY_BEAT_SCHEDULE)."""

import logging

from celery import shared_task

from apps.core.tenant_context import for_each_organisation

logger = logging.getLogger(__name__)


@shared_task(name="customers.check_store_credit_balances", bind=True, max_retries=3)
def check_store_credit_balances(self):
    """Daily: customers' store-credit balances (plus money held for undelivered sales) must equal
    the GL balance of 2050 Customer Deposits. A gap is logged and the managers get a bell
    notification; the same figures show in GL Health."""
    from apps.customers.store_credit import deposits_reconciliation
    from apps.sales.refunds import approver_users

    def _check(org):
        recon = deposits_reconciliation(org)
        if recon["reconciled"] and not recon["drift"]:
            return 0
        logger.warning("Store credit check failed for org %s: variance %s, %d drifted customers",
                       org.id, recon["variance"], len(recon["drift"]))
        try:
            from apps.notifications.services import notify
            notify(
                org, approver_users(org), category="system",
                title="Customer deposits do not match the ledger",
                body=f"Store credit and money held for customers differ from the ledger by {recon['variance']}. "
                     "Open GL Health to see where.",
                link="/accounting/gl-health",
            )
        except Exception:
            logger.debug("store credit alert not sent", exc_info=True)
        return 1

    result = for_each_organisation(_check, task_name="customers.check_store_credit_balances")
    return {"organisations_flagged": result["processed"]}
