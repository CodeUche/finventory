"""
Start customers with store credit from a signed, customer-by-customer list. The ONLY way to
create an opening store-credit balance (there is no screen and the customer form cannot do it).

    python manage.py post_store_credit_opening --organisation <uuid> --file list.csv \
        --document-ref "Signed list 2026-11-24" --as-of 2026-11-24 --user owner@example.com

The CSV has a header row: customer_code,amount. One balanced entry is posted
(DR Opening balance equity, CR 2050 Customer Deposits) and one ledger row per customer.
Nothing is written unless every row is valid.
"""

import csv
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from apps.authentication.models import User
from apps.customers import store_credit as sc
from apps.tenancy.models import Organisation


class Command(BaseCommand):
    help = "Post opening store-credit balances from a signed customer list (documented entry only)."

    def add_arguments(self, parser):
        parser.add_argument("--organisation", required=True)
        parser.add_argument("--file", required=True)
        parser.add_argument("--document-ref", required=True, help="Name of the signed list this comes from")
        parser.add_argument("--as-of", required=True, help="YYYY-MM-DD, normally the day before go-live")
        parser.add_argument("--user", required=True, help="Email of the person posting it")

    def handle(self, *args, **opts):
        try:
            org = Organisation.objects.get(pk=opts["organisation"])
            actor = User.objects.get(email=opts["user"])
            as_of = date.fromisoformat(opts["as_of"])
        except (Organisation.DoesNotExist, User.DoesNotExist, ValueError) as exc:
            raise CommandError(f"Could not read the arguments: {exc}")
        from apps.core.tenant_context import organisation_context
        with open(opts["file"], newline="", encoding="utf-8") as fh:
            rows = [{"customer_code": r["customer_code"].strip(), "amount": r["amount"].strip()} for r in csv.DictReader(fh)]
        with organisation_context(org.id):
            try:
                entry = sc.post_opening_balances(
                    org, rows, actor=actor, entry_date=as_of, document_ref=opts["document_ref"])
            except sc.StoreCreditError as exc:
                raise CommandError(str(exc))
        self.stdout.write(self.style.SUCCESS(f"Posted {len(rows)} opening balances in entry {entry.id}."))
