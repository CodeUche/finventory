"""Step 8: the phone path as the NON-owner database role, so row-level security really applies.

Skipped on SQLite. Run with:  pytest -c pytest_postgres.ini apps/mobile/tests/test_build_08_postgres_rls.py
(see apps/core/rls_testing.py for why the role switch matters).
"""

import json
import unittest

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings

from apps.core.rls_testing import as_app_role
from apps.customers.models import Customer

from .build_helpers import PHONE_ON, add_member, make_org, make_user, phone_client, phone_login, device

CUSTOMERS = "/api/v1/customers/"


def body(res):
    return json.loads(res.content)


@unittest.skipUnless(connection.vendor == "postgresql", "needs PostgreSQL to exercise row-level security")
@override_settings(**PHONE_ON)
class PhoneUnderRlsTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        self.other_owner = make_user("zed")
        self.other = make_org("Zed Shop", self.other_owner)
        Customer.objects.create(organisation=self.org, name="Mine")
        Customer.objects.create(organisation=self.other, name="Theirs")
        from apps.tenancy.models import Membership
        Membership.objects.filter(user=self.owner, organisation=self.org).update(mobile_level="full")

    def test_sign_in_read_create_and_isolation_as_the_app_role(self):
        with as_app_role():
            res, _ = phone_login(self.owner.email, device(1))
            self.assertEqual(res.status_code, 200, res.content)
            access = res.data["tokens"]["access"]
            c = phone_client(access, self.org.id)
            r = c.get(CUSTOMERS)
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual([x["name"] for x in body(r)["results"]], ["Mine"])
            # another business: not a member, so closed
            r = phone_client(access, self.other.id).get(CUSTOMERS)
            self.assertEqual(r.status_code, 403, r.content)
            # create with a key, replay with the same key
            r1 = c.post(CUSTOMERS, {"name": "New"}, format="json", HTTP_IDEMPOTENCY_KEY="k1")
            r2 = c.post(CUSTOMERS, {"name": "New"}, format="json", HTTP_IDEMPOTENCY_KEY="k1")
            self.assertEqual((r1.status_code, r2.status_code), (201, 201), (r1.content, r2.content))
            self.assertEqual(body(r1)["id"], body(r2)["id"])
            # refresh works too
            rr = phone_client(access).post("/api/v1/mobile/auth/refresh/",
                                           {"refresh": res.data["tokens"]["refresh"]},
                                           format="json")
            self.assertEqual(rr.status_code, 200, rr.content)
            # the session list is the person's own
            ok = phone_client(rr.data["tokens"]["access"]).get(
                "/api/v1/mobile/sessions/")
            self.assertEqual(ok.status_code, 200, ok.content)

    def test_a_forged_foreign_key_is_refused_under_rls(self):
        from apps.inventory.models import Category
        theirs = Category.objects.create(organisation=self.other, name="Theirs")
        with as_app_role():
            res, _ = phone_login(self.owner.email, device(1))
            c = phone_client(res.data["tokens"]["access"], self.org.id)
            r = c.post("/api/v1/inventory/products/",
                       {"sku": "S1", "name": "P", "selling_price": "10.00", "unit_of_measure": "unit",
                        "category": str(theirs.id)}, format="json", HTTP_IDEMPOTENCY_KEY="p1")
            self.assertEqual(r.status_code, 400, r.content)
