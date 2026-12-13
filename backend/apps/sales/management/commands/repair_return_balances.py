"""
Correct the balance on invoices that had a return before returns reduced it.

Dry run by default; --apply writes. Safe to run again: the balance is worked out from the
invoice's payments and returns, not adjusted by a step. The ledger and the customer's own
balance were already right and are not touched.

    python manage.py repair_return_balances            # list what would change
    python manage.py repair_return_balances --apply
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.core.models import AuditLog
from apps.core.tenant_context import for_each_organisation
from apps.sales import balances
from apps.sales.models import Invoice, SaleReturn
from apps.tenancy.models import Organisation


class Command(BaseCommand):
    help = "Correct what is owed on invoices with returns (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the corrected balances.")

    def handle(self, *args, apply=False, **options):
        def _repair(org):
            changed = 0
            returned_ids = SaleReturn.objects.filter(organisation=org).values("invoice_id")
            ids = list(Invoice.objects.filter(organisation=org, id__in=returned_ids)
                       .exclude(status__in=("voided", "draft", "proforma"))
                       .values_list("id", flat=True))
            for pk in ids:
                with transaction.atomic():
                    invoice = Invoice.objects.select_for_update().get(pk=pk, organisation=org)
                    due, status = invoice.amount_due, invoice.status
                    invoice.amount_due = balances.balance_due(invoice)
                    invoice.status = balances.settled_status(invoice)
                    if (invoice.amount_due, invoice.status) == (due, status):
                        continue
                    changed += 1
                    self.stdout.write(
                        f"{org.id} {invoice.invoice_number}: owed {due:.2f} -> {invoice.amount_due:.2f}, "
                        f"status {status} -> {invoice.status}")
                    if apply:
                        balances.store_balance(invoice)
                        # same transaction as the change: no repair without a record of it
                        AuditLog.log(
                            action=AuditLog.UPDATE, organisation=org,
                            model_name="Invoice", object_id=invoice.pk,
                            object_repr=invoice.invoice_number,
                            changes={"source": "repair_return_balances",
                                     "old_amount_due": f"{due:.2f}", "new_amount_due": f"{invoice.amount_due:.2f}",
                                     "old_status": status, "new_status": invoice.status},
                        )
            return changed

        # every business, switched off ones too: their books are still read
        result = for_each_organisation(_repair, task_name="repair_return_balances",
                                       queryset=Organisation.objects.all())
        verb = "corrected" if apply else "would be corrected (dry run; use --apply)"
        self.stdout.write(f"{result['processed']} invoice(s) {verb}.")
        if result["failed"]:
            self.stderr.write(f"{result['failed']} business(es) could not be checked. See the log.")
