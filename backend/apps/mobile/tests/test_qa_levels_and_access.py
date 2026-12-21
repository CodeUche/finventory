"""
QA: levels (Off, View only, Full), token separation, who may set a level, and the founder's rule of
2026-12-18: no edit, cancel or delete of money records from a phone, no password reset, no account deletion.
"""

from datetime import date
from decimal import Decimal

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

from apps.core.models import AuditLog
from apps.customers.models import Customer
from apps.inventory.models import Product
from apps.mobile.allowlist import ALLOWLIST
from apps.tenancy.models import Membership

from .qa_helpers import (CUSTOMERS, EXPENSES, INVOICES, M, PASSWORD, PHONE_ON, PRODUCTS, PhoneCase, error_code, join,
                         make_user, phone_client, phone_for, sign_in, turn_on_mfa, web_client)
from .test_qa_deny_by_default import DUMMY_UUID, action_for, all_routes

import uuid
import pyotp


def key():
    return {"HTTP_IDEMPOTENCY_KEY": uuid.uuid4().hex}


class LevelsTest(PhoneCase):
    def test_default_level_is_off_for_everyone_and_sign_in_is_refused(self):
        self.assertEqual(set(Membership.objects.values_list("mobile_level", flat=True)), {"off"})
        res = sign_in(self.owner_a)
        self.assertEqual((res.status_code, error_code(res)), (403, "mobile_access_off"))

    def test_off_after_sign_in_is_refused_on_the_very_next_request(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "view")
        self.assertEqual(phone.get(CUSTOMERS).status_code, 200)
        Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="off")
        res = phone.get(CUSTOMERS)
        self.assertEqual((res.status_code, error_code(res)), (403, "mobile_access_off"))

    def _sale(self):
        """A sale body that passes the gate only if the level allows it (the ids need not exist: the level check
        runs first). Real sales are tested in test_qa_phone_sale."""
        return {"warehouse_id": str(DUMMY_UUID), "payment_method": "cash",
                "items": [{"product_id": str(DUMMY_UUID), "quantity": 1}]}

    def test_view_only_reads_and_every_write_is_refused(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "view")
        self.assertEqual(phone.get(CUSTOMERS).status_code, 200)
        self.assertEqual(phone.get(PRODUCTS).status_code, 200)
        for path, body in ((INVOICES, self._sale()), (f"{INVOICES}{DUMMY_UUID}/pay/", {"amount": "1.00", "method": "cash"})):
            res = phone.post(path, body, format="json", **key())
            self.assertEqual((res.status_code, error_code(res)), (403, "mobile_level_too_low"), path)
        for path, body in ((CUSTOMERS, {"name": "Blocked Customer"}),
                           (PRODUCTS, {"sku": "BLK-1", "name": "Blocked", "selling_price": "10.00"})):
            res = phone.post(path, body, format="json", **key())
            self.assertEqual(res.status_code, 403, path)
        self.assertFalse(Customer.objects.filter(name="Blocked Customer").exists())
        self.assertFalse(Product.objects.filter(sku="BLK-1").exists())

    def test_full_passes_the_gate_for_a_sale(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        res = phone.post(INVOICES, self._sale(), format="json", **key())
        self.assertNotEqual(res.status_code, 403, res.content)      # refused later for the made-up ids, not by the gate

    def test_lowering_full_to_view_takes_effect_on_the_next_request_without_a_new_pass(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        self.assertNotEqual(phone.post(INVOICES, self._sale(), format="json", **key()).status_code, 403)
        Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="view")
        res = phone.post(INVOICES, self._sale(), format="json", **key())
        self.assertEqual((res.status_code, error_code(res)), (403, "mobile_level_too_low"))

    def test_a_person_at_full_in_one_business_is_off_in_another(self):
        join(self.org_b, self.owner_a, "manager", level="off")
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        # ask for business B with the same pass
        creds = phone._credentials
        other = APIClient()
        other.credentials(**{**creds, "HTTP_X_ORGANISATION_ID": str(self.org_b.id)})
        res = other.get(CUSTOMERS)
        self.assertEqual((res.status_code, error_code(res)), (403, "mobile_access_off"))

    def test_the_level_is_a_ceiling_not_a_grant(self):
        """A viewer role at Full still cannot create: the ticks on the view still run after the gate."""
        viewer = make_user("viewer")
        join(self.org_a, viewer, "viewer")
        phone, _ = phone_for(viewer, self.org_a, "full")
        res = phone.post(CUSTOMERS, {"name": "Viewer Made"}, format="json", **key())
        self.assertIn(res.status_code, (403,), res.content)
        self.assertFalse(Customer.objects.filter(name="Viewer Made").exists())

    def test_employee_and_partner_contact_roles_never_reach_the_phone(self):
        for role in ("employee", "partner_contact"):
            user = make_user(role.replace("_", ""))
            join(self.org_a, user, role, level="full")
            res = sign_in(user)
            self.assertEqual(res.status_code, 403, role)


class TokenSeparationTest(PhoneCase):
    def test_desktop_token_is_refused_by_the_mobile_scheme(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        jwt = str(RefreshToken.for_user(self.owner_a).access_token)
        Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="full")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Mobile {jwt}", HTTP_X_ORGANISATION_ID=str(self.org_a.id))
        res = client.get(CUSTOMERS)
        self.assertEqual(res.status_code, 401)
        res = client.get(f"{M}/me/")
        self.assertEqual(res.status_code, 401)

    def test_mobile_token_is_refused_on_desktop_routes(self):
        _, tokens = phone_for(self.owner_a, self.org_a, "full")
        bearer = APIClient()
        bearer.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}", HTTP_X_ORGANISATION_ID=str(self.org_a.id))
        for path in (CUSTOMERS, f"{M}/access/", "/api/v1/accounting/accounts/"):
            self.assertEqual(bearer.get(path).status_code, 401, path)
        # and the real desktop routes, reached with the Mobile word, are closed by the allow-list
        phone = phone_client(tokens["access"], self.org_a.id)
        for path in ("/api/v1/accounting/accounts/", "/api/v1/auth/change-password/", "/api/v1/tenancy/organisations/"):
            res = phone.get(path)
            self.assertIn(res.status_code, (401, 403, 405), path)

    def test_desktop_still_works_with_a_normal_token(self):
        """Control: the same routes answer a real desktop client, so the refusals above are not an accident."""
        web = web_client(self.owner_a, self.org_a)
        self.assertEqual(web.get(CUSTOMERS).status_code, 200)

    def test_refresh_secret_and_challenge_are_not_access_passes(self):
        _, tokens = phone_for(self.owner_a, self.org_a, "full")
        for fake in (tokens["refresh"], "m1.garbage", "", "abc def"):
            c = phone_client(fake, self.org_a.id)
            self.assertEqual(c.get(CUSTOMERS).status_code, 401, fake[:8])

    def test_a_phone_pass_cannot_change_a_level(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        target = Membership.objects.get(user=self.member_a, organisation=self.org_a)
        res = phone.patch(f"{M}/access/{target.id}/", {"mobile_level": "full", "password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 401)
        target.refresh_from_db()
        self.assertEqual(target.mobile_level, "off")


class SetLevelTest(PhoneCase):
    def setUp(self):
        super().setUp()
        self.target = Membership.objects.get(user=self.member_a, organisation=self.org_a)
        self.url = f"{M}/access/{self.target.id}/"

    def _patch(self, user, level, password=None, org=None, url=None, **extra):
        body = {"mobile_level": level, **({"password": password} if password is not None else {}), **extra}
        return web_client(user, org or self.org_a).patch(url or self.url, body, format="json")

    def test_owner_raises_with_password_and_it_is_saved(self):
        res = self._patch(self.owner_a, "view", PASSWORD)
        self.assertEqual(res.status_code, 200, res.content)
        self.target.refresh_from_db()
        self.assertEqual(self.target.mobile_level, "view")

    def test_raise_without_or_with_wrong_password_is_refused_and_nothing_changes(self):
        for pw in (None, "", "wrong-password"):
            res = self._patch(self.owner_a, "full", pw)
            self.assertEqual(res.status_code, 400, pw)
        self.target.refresh_from_db()
        self.assertEqual(self.target.mobile_level, "off")

    def test_wrong_passwords_count_toward_the_lock(self):
        for _ in range(5):
            self._patch(self.owner_a, "full", "nope-nope")
        self.owner_a.refresh_from_db()
        self.assertGreaterEqual(self.owner_a.failed_login_attempts, 5)
        self.assertIsNotNone(self.owner_a.locked_until)
        res = self._patch(self.owner_a, "full", PASSWORD)
        self.assertIn(res.status_code, (429, 403), "a locked person must not be able to raise a level")
        self.target.refresh_from_db()
        self.assertEqual(self.target.mobile_level, "off")

    def test_lowering_needs_no_password_and_is_felt_on_the_next_phone_request(self):
        admin_m = Membership.objects.get(user=self.admin_a, organisation=self.org_a)
        phone, _ = phone_for(self.admin_a, self.org_a, "full")
        self.assertEqual(phone.get(CUSTOMERS).status_code, 200)
        res = self._patch(self.owner_a, "off", url=f"{M}/access/{admin_m.id}/")
        self.assertEqual(res.status_code, 200, res.content)
        denied = phone.get(CUSTOMERS)
        self.assertEqual((denied.status_code, error_code(denied)), (403, "mobile_access_off"))

    def test_five_raise_attempts_an_hour_per_person(self):
        with override_settings(MOBILE_LEVEL_RAISE_PER_HOUR=2):
            codes = []
            for _ in range(3):
                Membership.objects.filter(pk=self.target.pk).update(mobile_level="off")
                codes.append(self._patch(self.owner_a, "view", PASSWORD).status_code)
        self.assertEqual(codes[-1], 429)

    def test_a_person_with_2step_on_needs_the_code_to_raise(self):
        secret = turn_on_mfa(self.owner_a)
        res = self._patch(self.owner_a, "view", PASSWORD)
        self.assertEqual(res.status_code, 400)
        self.target.refresh_from_db()
        self.assertEqual(self.target.mobile_level, "off")
        res = self._patch(self.owner_a, "view", PASSWORD, mfa_code=pyotp.TOTP(secret).now())
        self.assertEqual(res.status_code, 200, res.content)

    def test_plain_member_cannot_set_anything(self):
        for level in ("view", "off"):
            res = self._patch(self.member_a, level, PASSWORD)
            self.assertEqual(res.status_code, 403)
        self.assertEqual(web_client(self.member_a, self.org_a).get(f"{M}/access/").status_code, 403)

    def test_admin_may_set_members_but_not_self_owner_or_another_admin(self):
        ok = self._patch(self.admin_a, "view", PASSWORD)
        self.assertEqual(ok.status_code, 200, ok.content)
        admin2 = make_user("admin2")
        join(self.org_a, admin2, "admin")
        owner_m = Membership.objects.get(user=self.owner_a, organisation=self.org_a)
        admin_m = Membership.objects.get(user=self.admin_a, organisation=self.org_a)
        admin2_m = Membership.objects.get(user=admin2, organisation=self.org_a)
        for m in (admin_m, owner_m, admin2_m):
            res = self._patch(self.admin_a, "full", PASSWORD, url=f"{M}/access/{m.id}/")
            self.assertEqual(res.status_code, 403, m.role)
            m.refresh_from_db()
            self.assertEqual(m.mobile_level, "off", m.role)

    def test_roles_that_cannot_use_the_phone_cannot_be_given_a_level(self):
        emp = make_user("emp")
        m = join(self.org_a, emp, "employee")
        res = self._patch(self.owner_a, "view", PASSWORD, url=f"{M}/access/{m.id}/")
        self.assertEqual(res.status_code, 400)
        m.refresh_from_db()
        self.assertEqual(m.mobile_level, "off")

    def test_garbage_levels_are_refused(self):
        for level in ("admin", "FULL", "", "2", "full "):
            self.assertEqual(self._patch(self.owner_a, level, PASSWORD).status_code, 400, level)
        self.target.refresh_from_db()
        self.assertEqual(self.target.mobile_level, "off")

    def test_cross_tenant_owner_of_b_cannot_read_or_change_a(self):
        res = self._patch(self.owner_b, "full", PASSWORD, org=self.org_b)       # A's membership id, B's header
        self.assertEqual(res.status_code, 404)
        self.target.refresh_from_db()
        self.assertEqual(self.target.mobile_level, "off")
        # B's owner pointing the header at A is refused outright
        res = self._patch(self.owner_b, "full", PASSWORD, org=self.org_a)
        self.assertIn(res.status_code, (403, 404))
        self.target.refresh_from_db()
        self.assertEqual(self.target.mobile_level, "off")
        listing = web_client(self.owner_b, self.org_b).get(f"{M}/access/")
        emails = {row["email"] for row in listing.data["results"]}
        self.assertEqual(emails, {self.owner_b.email})

    def test_every_change_is_audited_with_from_and_to_and_the_person_is_told(self):
        self._patch(self.owner_a, "view", PASSWORD)
        entry = AuditLog.objects.filter(model_name="tenancy.Membership.mobile_level").latest("created_at")
        self.assertEqual(entry.changes["mobile_level"], {"old": "off", "new": "view"})
        self.assertEqual(entry.user_id, self.owner_a.id)
        self.assertEqual(entry.organisation_id, self.org_a.id)
        from apps.notifications.models import Notification
        self.assertTrue(Notification.objects.filter(recipient=self.member_a, title="Your phone access was changed").exists())


# ── founder decision 2026-12-18: nothing that edits, cancels or deletes a money record ──

EXPECTED_WRITES = {
    ("apps.mobile.views.LogoutView", "post"),
    ("apps.mobile.views.SessionDetailView", "delete"),            # the person's OWN phone list, not a business record
    ("apps.mobile.views.SessionRevokeAllView", "post"),
    ("apps.notifications.views.NotificationViewSet", "mark_read"),
    ("apps.notifications.views.NotificationViewSet", "mark_all_read"),
    # founder 2026-12-19: the phone may create a sale and record a payment; nothing else writes a business record.
    # Customer, product and expense create are read-only again (on hold).
    ("apps.sales.views.InvoiceViewSet", "create"),
    ("apps.sales.views.InvoiceViewSet", "pay"),
    # v1.0 account screen: delete MY OWN account. Password (and the 2-step or emailed code) is checked inside;
    # it never edits a business record. Covered below and in test_account_a1.
    ("apps.mobile.views_account.DeleteAccountView", "post"),
}
THE_TWO_MONEY_WRITES = {("apps.sales.views.InvoiceViewSet", "create"), ("apps.sales.views.InvoiceViewSet", "pay")}
MONEY_WORDS = ("invoice", "payment", "expense", "bill", "receipt", "journal", "refund", "return", "credit", "payroll",
               "ledger", "account", "budget", "asset", "tax", "vat", "wht", "quote", "order", "pos", "till", "payout")
EDIT_ACTIONS = {"update", "partial_update", "destroy", "put", "patch", "delete"}
EDIT_WORDS = ("delete", "void", "cancel", "edit", "update", "reverse", "refund", "pay", "adjust", "approve",
              "post", "reconcile", "write_off", "settle", "apply", "topup", "cash_out", "opening")


@override_settings(**PHONE_ON)
class NoMoneyEditsTest(PhoneCase):
    def test_the_write_entries_on_the_list_are_exactly_the_expected_ones(self):
        """Pin: adding ANY other write entry (edit, delete, cancel, pay) fails here and forces a decision."""
        writes = {k for k, e in ALLOWLIST.items() if e.methods != frozenset({"GET"})}
        self.assertEqual(writes, EXPECTED_WRITES)

    def test_no_entry_uses_put_patch_or_delete_on_a_business_record(self):
        for (cls, action), entry in ALLOWLIST.items():
            if cls.startswith("apps.mobile.views.") or (cls, action) in THE_TWO_MONEY_WRITES:
                continue
            self.assertTrue(entry.methods <= {"GET", "POST"}, (cls, action))
            self.assertNotIn(action, EDIT_ACTIONS, (cls, action))
            self.assertFalse(any(w in action for w in EDIT_WORDS if w != "post"), (cls, action))

    def test_expense_create_is_off_and_the_switch_defaults_to_off(self):
        from django.conf import settings
        self.assertFalse(settings.MOBILE_ALLOW_EXPENSE_CREATE)
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        res = phone.post(EXPENSES, {"amount": "100.00", "description": "tea", "expense_date": str(date.today())},
                         format="json", **key())
        self.assertEqual((res.status_code, error_code(res)), (403, "mobile_endpoint_not_allowed"))

    def test_every_edit_cancel_delete_route_in_the_project_is_closed_to_the_phone(self):
        routes, _ = all_routes()
        candidates = []
        for path, cls, actions in routes:
            if cls is None or actions is None or not path.startswith("/api/"):
                continue
            for method, action in actions.items():
                if action in EDIT_ACTIONS or any(w in action for w in EDIT_WORDS):
                    candidates.append((method, path, cls, action))
        self.assertGreater(len(candidates), 100)
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        bad = []
        for method, path, cls, action in candidates:
            if (cls, action) in THE_TWO_MONEY_WRITES:
                continue          # the founder's two allowed writes; their rules are in test_qa_phone_sale
            if (cls, action) in ALLOWLIST:
                bad.append(("ON THE LIST", cls, action))
                continue
            res = getattr(phone, method)(path, {} if method in ("post", "put", "patch") else None,
                                         **({"format": "json"} if method in ("post", "put", "patch") else {}))
            if res.status_code not in (401, 403, 404, 405):
                bad.append((method, path, res.status_code))
        self.assertEqual(bad, [])

    def test_real_records_survive_an_attempt_to_edit_or_delete_them_from_a_phone(self):
        web = web_client(self.owner_a, self.org_a)
        cust = web.post(CUSTOMERS, {"name": "Keep Me", "phone": "0800"}, format="json")
        self.assertEqual(cust.status_code, 201, cust.content)
        prod = web.post(PRODUCTS, {"sku": "KEEP-1", "name": "Keep Product", "selling_price": "500.00"}, format="json")
        self.assertEqual(prod.status_code, 201, prod.content)
        exp = web.post(EXPENSES, {"amount": "1500.00", "description": "Keep expense",
                                  "expense_date": str(date.today()), "payment_method": "cash"}, format="json")
        self.assertIn(exp.status_code, (200, 201), exp.content)
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        cid, pid, eid = cust.data["id"], prod.data["id"], exp.data["id"]
        attempts = [
            ("patch", f"{CUSTOMERS}{cid}/", {"name": "Hacked"}),
            ("put", f"{CUSTOMERS}{cid}/", {"name": "Hacked"}),
            ("delete", f"{CUSTOMERS}{cid}/", None),
            ("post", f"{CUSTOMERS}{cid}/set-opening-balance/", {"amount": "999999"}),
            ("post", f"{CUSTOMERS}{cid}/record_debit/", {"amount": "999999"}),
            ("patch", f"/api/v1/inventory/products/{pid}/", {"selling_price": "1.00"}),
            ("delete", f"/api/v1/inventory/products/{pid}/", None),
            ("put", f"{EXPENSES}{eid}/", {"amount": "1.00"}),
            ("patch", f"{EXPENSES}{eid}/", {"amount": "1.00"}),
            ("delete", f"{EXPENSES}{eid}/", None),
            ("post", f"{INVOICES}{DUMMY_UUID}/delete_invoice/", {}),
            ("delete", f"{INVOICES}{DUMMY_UUID}/", None),
            ("patch", f"{INVOICES}{DUMMY_UUID}/", {"status": "cancelled"}),
        ]
        for method, path, body in attempts:
            res = getattr(phone, method)(path, body, **({"format": "json"} if body is not None else {}), **key())
            self.assertEqual((res.status_code, error_code(res)), (403, "mobile_endpoint_not_allowed"), (method, path))
        c = Customer.objects.get(pk=cid)
        self.assertEqual((c.name, c.is_active), ("Keep Me", True))
        p = Product.objects.get(pk=pid)
        self.assertEqual(p.selling_price, Decimal("500.00"))
        from apps.expenses.models import Expense
        e = Expense.objects.get(pk=eid)
        self.assertEqual(e.amount, Decimal("1500.00"))


@override_settings(**PHONE_ON)
class NoPasswordResetOrAccountDeletionTest(PhoneCase):
    def _routes(self):
        out = []
        for path, cls, actions in all_routes()[0]:
            low = path.lower()
            if not path.startswith("/api/") or cls is None:
                continue
            if ("password" in low or "reset" in low or "forgot" in low or "delete-account" in low
                    or "account/delete" in low or "deactivate" in low or "close-account" in low
                    or "delete_account" in low or "erase" in low or "gdpr" in low or "anonymi" in low
                    or ("delete" in low and "/auth/" in low) or ("account" in low and "delet" in low)):
                out.append((path, cls, actions))
        return out

    def test_there_are_such_routes_and_none_is_on_the_allow_list(self):
        found = self._routes()
        names = {c for _p, c, _a in found}
        self.assertIn("apps.mobile.views_account.MobileResetRequestView", names)
        self.assertIn("apps.mobile.views_account.MobileResetConfirmView", names)
        self.assertIn("apps.mobile.views_account.DeleteAccountView", names)
        self.assertIn("apps.authentication.views.PasswordResetRequestView", names)
        self.assertIn("apps.authentication.views.PasswordResetConfirmView", names)
        self.assertIn("apps.authentication.views.ChangePasswordView", names)
        for path, cls, actions in found:
            if cls == "apps.mobile.views_account.DeleteAccountView":
                continue          # the phone's own delete-my-account screen, on the list on purpose (tested below)
            for method in ("get", "post", "put", "patch", "delete"):
                self.assertNotIn((cls, action_for(method, actions)), ALLOWLIST, (path, method))
        on_list = {k for k in ALLOWLIST if "reset" in k[0].lower() or "password" in k[0].lower()
                   or "DeleteAccount" in k[0]}
        self.assertEqual(on_list, {("apps.mobile.views_account.DeleteAccountView", "get"),
                                   ("apps.mobile.views_account.DeleteAccountView", "post")})

    def test_a_phone_pass_cannot_use_the_signed_in_ones(self):
        """Change-password and any deletion route need a signed-in person: the phone pass is refused."""
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        before = self.owner_a.password
        res = phone.post("/api/v1/auth/change-password/",
                         {"old_password": PASSWORD, "new_password": "BrandNew#98765", "confirm_password": "BrandNew#98765"},
                         format="json")
        self.assertIn(res.status_code, (401, 403))
        self.owner_a.refresh_from_db()
        self.assertEqual(self.owner_a.password, before)
        for path, cls, actions in self._routes():
            if cls.endswith(("PasswordResetRequestView", "PasswordResetConfirmView", "MobileResetRequestView",
                             "MobileResetConfirmView", "DeleteAccountView")):
                continue          # public by design: they never use the pass (checked in the next test)
            for method in ("post", "delete"):
                r = getattr(phone, method)(path, {} if method == "post" else None, **({"format": "json"} if method == "post" else {}))
                self.assertIn(r.status_code, (400, 401, 403, 404, 405, 429) if _public(cls) else (401, 403, 404, 405), (method, path))

    def test_phone_delete_my_account_needs_the_password_and_changes_nothing_without_it(self):
        from apps.mobile.account_models import AccountDeletionRequest
        phone, _ = phone_for(self.owner_a, self.org_a, "view")           # the screen is open at any level
        url = "/api/v1/mobile/account/delete/"
        self.assertEqual(phone.get(url).status_code, 200)
        for body in ({}, {"password": "wrong-password-1"}, {"password": 12345}):      # 5 tries an hour are allowed
            res = phone.post(url, body, format="json")
            self.assertIn(res.status_code, (400, 401, 403, 429), (body, res.content))
        self.owner_a.refresh_from_db()
        self.assertTrue(self.owner_a.is_active)
        self.assertEqual(AccountDeletionRequest.objects.filter(user=self.owner_a).count(), 0)
        # a business record is never touched by this screen
        from apps.tenancy.models import Organisation
        self.assertTrue(Organisation.objects.filter(pk=self.org_a.pk).exists())
        # the right password alone (no 2-step on this account) only mails a code: nothing is requested yet
        res = phone.post(url, {"password": PASSWORD}, format="json")
        self.assertEqual((res.status_code, error_code(res)), (409, "sole_owner_confirmation_needed"), res.content)
        res = phone.post(url, {"password": PASSWORD, "acknowledge_business_kept": True}, format="json")
        self.assertEqual(res.status_code, 202, res.content)
        self.assertEqual(AccountDeletionRequest.objects.filter(user=self.owner_a).count(), 0)
        self.owner_a.refresh_from_db()
        self.assertTrue(self.owner_a.is_active)

    def test_the_mobile_reset_routes_are_public_and_ignore_the_pass(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        anon = APIClient()
        for path in ("/api/v1/mobile/auth/password-reset/", "/api/v1/mobile/auth/password-reset/confirm/"):
            self.assertEqual(phone.post(path, {}, format="json").status_code,
                             anon.post(path, {}, format="json").status_code, path)

    def test_public_reset_routes_ignore_the_pass_and_do_nothing_for_it(self):
        """The reset screens are public on the server. A phone pass changes nothing about them, and a reset still
        revokes every phone (covered in test_qa_sessions)."""
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        anon = APIClient()
        for path in ("/api/v1/auth/password-reset/", "/api/v1/auth/password-reset/confirm/"):
            self.assertEqual(phone.post(path, {}, format="json").status_code,
                             anon.post(path, {}, format="json").status_code, path)


def _public(cls_path):
    from .test_qa_deny_by_default import _sees_phone_pass
    return not _sees_phone_pass(cls_path)
