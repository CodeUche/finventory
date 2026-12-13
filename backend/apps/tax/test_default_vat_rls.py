"""
The default VAT classes under row-level security, as the restricted role the app
runs as.

    pytest -c pytest_postgres.ini apps/tax/test_default_vat_rls.py
"""

import unittest
import uuid
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps as django_apps
from django.db import connection
from django.test import TransactionTestCase

from apps.authentication.models import User
from apps.core.rls_testing import as_app_role, assert_rls_is_really_on, rls_available
from apps.core.tenant_context import organisation_context
from apps.tax.models import TaxClass
from apps.tenancy.services import OrganisationService


def _org(tag):
    owner = User.objects.create_user(
        email=f"vat_{tag}_{uuid.uuid4().hex[:8]}@example.com", password="TestPass123!",
        first_name="V", last_name="Owner", is_verified=True,
    )
    return OrganisationService.create_organisation(
        name=f"VAT {tag} {uuid.uuid4().hex[:6]}", owner=owner, extra={"country": "NG"})


def _names(org):
    with organisation_context(org.id):
        return sorted(TaxClass.objects.filter(organisation=org).values_list("name", flat=True))


@unittest.skipUnless(rls_available(), "PostgreSQL required")
class DefaultVatClassesUnderRLS(TransactionTestCase):
    def test_new_business_and_backfill(self):
        seed = import_module("apps.tax.migrations.0010_default_vat_classes").seed
        with as_app_role():
            assert_rls_is_really_on(self, "tax_taxclass")
            a, b = _org("a"), _org("b")
            self.assertEqual(_names(a), ["Exempt", "Standard", "Zero-rated"])
            for org in (a, b):
                with organisation_context(org.id):
                    TaxClass.all_objects.filter(organisation=org).delete()
                self.assertEqual(_names(org), [])
            seed(django_apps, SimpleNamespace(connection=connection))
            self.assertEqual(_names(a), ["Exempt", "Standard", "Zero-rated"])
            self.assertEqual(_names(b), ["Exempt", "Standard", "Zero-rated"])
            with organisation_context(a.id):   # one business never sees another's
                self.assertEqual(TaxClass.objects.filter(organisation=b).count(), 0)
