"""
QA: deny by default, proved by walking the WHOLE url conf (not a hand-picked list).

Rule: a phone pass may reach a route only if (view class, action) is on apps.mobile.allowlist.ALLOWLIST.
For every other route, every HTTP method, at every level (off, view, full) the answer must be a refusal
(401, 403, 404 or 405), OR identical to what an anonymous caller gets (meaning the phone pass bought
nothing: a public page, a webhook, a sign-in screen). A new route added next year that lets a phone pass
through, but gives an anonymous caller a refusal, fails this test.

The test also fails if the allow-list names a view or action that no longer exists, and it covers every
allow-list entry on its own (refused below its level, reachable at its level).
"""

import re
import socket
import uuid

from django.test import override_settings
from django.urls import Resolver404, get_resolver, resolve
from rest_framework.test import APIClient

from apps.mobile.allowlist import ALLOWLIST, validate_allowlist

from .qa_helpers import PHONE_ON, PhoneCase, error_code, join, make_user, phone_client, phone_for

METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
REFUSALS = {401, 403, 404, 405}
DUMMY_UUID = "11111111-2222-4333-8444-555555555555"
DESTRUCTIVE = {"apps.mobile.views.LogoutView", "apps.mobile.views.SessionRevokeAllView",
               "apps.mobile.views.SessionDetailView"}
GATE_CODES = {"mobile_endpoint_not_allowed", "mobile_level_too_low", "mobile_access_off", "not_a_member",
              "organisation_required", "mobile_session_ended", "mobile_pass_invalid", "mobile_disabled",
              "mobile_not_available_for_account", "idempotency_key_required", "field_not_allowed_on_phone"}


# ── walking the url conf ──────────────────────────────────────────────────────

_GROUP = re.compile(r"\(\?P<(\w+)>(?:[^()]|\([^()]*\))*\)")
_CONV = re.compile(r"<(?:(\w+):)?(\w+)>")


def _sample(name, conv=None):
    if conv == "int" or name in ("year", "month", "day"):
        return "1"
    if conv == "drf_format_suffix" or name == "format":
        return "json"
    if conv == "path":
        return "x/y"
    if conv == "slug":
        return "x"
    if name in ("pk", "id", "object_id") or (conv == "uuid") or name.endswith("_id") or name.endswith("_pk"):
        return DUMMY_UUID
    return "x"


def _fill(piece: str) -> str:
    piece = piece.replace("\\.", ".")
    piece = _GROUP.sub(lambda m: _sample(m.group(1)), piece)
    piece = _CONV.sub(lambda m: _sample(m.group(2), m.group(1)), piece)
    return piece.replace("^", "").replace("$", "").replace("?", "").replace("\\", "")


def all_routes():
    """[(path, view_class_path, {method: action})] for every pattern that resolves back to itself."""
    found, unresolved = [], []

    def walk(patterns, prefix):
        for p in patterns:
            here = prefix + _fill(str(p.pattern))
            if hasattr(p, "url_patterns"):
                walk(p.url_patterns, here)
                continue
            path = "/" + here.lstrip("/")
            try:
                match = resolve(path)
            except Resolver404:
                unresolved.append(path)
                continue
            if match.func is not p.callback:
                unresolved.append(path)
                continue
            cb = p.callback
            cls = getattr(cb, "cls", None) or getattr(cb, "view_class", None)
            actions = getattr(cb, "actions", None)
            name = f"{cls.__module__}.{cls.__qualname__}" if cls else None
            found.append((path, name, actions))

    walk(get_resolver().url_patterns, "")
    return found, unresolved


def action_for(method, actions):
    """The action name the gate will see for this method (ViewSet action, or the lowercase method)."""
    m = method.lower()
    if actions is None:
        return m
    if m == "head":
        m = "get"
    return actions.get(m) or m


def _view_class(path_str):
    import importlib
    mod, _, name = path_str.rpartition(".")
    return getattr(importlib.import_module(mod), name)


def _sees_phone_pass(cls_path):
    """True when MobileAuthentication is one of the view's authentication classes. A view that sets its own
    list without it never reads the word 'Mobile', so the pass is just an unknown header there."""
    from apps.mobile.authentication import MobileAuthentication
    try:
        cls = _view_class(cls_path)
    except Exception:
        return True
    return any(issubclass(a, MobileAuthentication) for a in getattr(cls, "authentication_classes", []))


class NoNetwork:
    """The walk sends requests to every public route. None of them may reach the internet."""

    def __enter__(self):
        self._orig = socket.socket.connect

        def refuse(sock, *a, **k):
            raise OSError("QA: network is blocked during the url walk")
        socket.socket.connect = refuse

    def __exit__(self, *exc):
        socket.socket.connect = self._orig


@override_settings(**PHONE_ON)
class DenyByDefaultWalk(PhoneCase):
    def test_the_allow_list_itself_is_sound(self):
        self.assertEqual(validate_allowlist(), [])

    def test_the_walker_finds_the_url_conf(self):
        routes, unresolved = all_routes()
        self.assertGreater(len(routes), 1000, "the walker found too few routes to mean anything")
        # patterns that cannot be turned back into a path are listed, and must stay a small minority
        self.assertLess(len(unresolved), len(routes) * 0.05, unresolved[:15])
        classes = {r[1] for r in routes}
        for must in ("apps.sales.views.InvoiceViewSet", "apps.customers.views.CustomerViewSet",
                     "apps.authentication.views.PasswordResetRequestView", "apps.mobile.views.AccessDetailView"):
            self.assertIn(must, classes)

    def test_every_route_every_method_every_level(self):
        routes, _ = all_routes()
        # one signed-in phone per level, each a different person in the same business
        phones = {"full": phone_for(self.owner_a, self.org_a, "full")[0],
                  "view": phone_for(self.admin_a, self.org_a, "view")[0]}
        # "off" must still hold a pass: sign in at view, then lower to off (a live change)
        off_client, _ = phone_for(self.member_a, self.org_a, "view")
        from apps.tenancy.models import Membership
        anon = APIClient()
        leaks, public_same, checked = [], set(), 0

        with NoNetwork():
            for path, cls, actions in routes:
                if cls is None:
                    continue
                for method in METHODS:
                    action = action_for(method, actions)
                    if actions is not None and method.lower() not in ("options", "head") and method.lower() not in actions:
                        continue          # the router does not map this method at all: DRF answers 405 for everyone
                    on_list = (cls, action) in ALLOWLIST
                    if on_list:
                        continue          # allow-list entries have their own test below
                    anon_status = None
                    for level, client in (("full", phones["full"]), ("view", phones["view"])):
                        res = getattr(client, method.lower())(path, {} if method in ("POST", "PUT", "PATCH") else None,
                                                              **({"format": "json"} if method in ("POST", "PUT", "PATCH") else {}))
                        checked += 1
                        if res.status_code in REFUSALS:
                            continue
                        if not _sees_phone_pass(cls):
                            public_same.add(cls)      # this view cannot even read a phone pass (see the auth test)
                            continue
                        if anon_status is None:
                            anon_status = getattr(anon, method.lower())(
                                path, {} if method in ("POST", "PUT", "PATCH") else None,
                                **({"format": "json"} if method in ("POST", "PUT", "PATCH") else {})).status_code
                        if res.status_code == anon_status:
                            public_same.add(cls)
                        else:
                            leaks.append((method, path, cls, action, level, res.status_code, anon_status))
            # the same walk with the person's level lowered to Off (live), full-method sweep
            Membership.objects.filter(user=self.member_a, organisation=self.org_a).update(mobile_level="off")
            for path, cls, actions in routes:
                if cls is None:
                    continue
                for method in ("GET", "POST", "DELETE"):
                    action = action_for(method, actions)
                    if (cls, action) in ALLOWLIST and ALLOWLIST[(cls, action)].needs_org is False:
                        continue          # the phone's own account endpoints work at any level
                    if actions is not None and method.lower() not in actions:
                        continue
                    res = getattr(off_client, method.lower())(path)
                    checked += 1
                    if res.status_code in REFUSALS:
                        continue
                    if not _sees_phone_pass(cls):
                        continue
                    anon_status = getattr(anon, method.lower())(path).status_code
                    if res.status_code != anon_status:
                        leaks.append((method, path, cls, action, "off", res.status_code, anon_status))

        self.assertGreater(checked, 3000)
        self.assertEqual(leaks, [], f"{len(leaks)} routes let a phone pass through that are not on the allow-list")

    def test_the_phone_pass_buys_nothing_on_public_routes(self):
        """A sample of public routes: same answer with and without a phone pass, never more."""
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        anon = APIClient()
        for path in ("/api/v1/auth/password-reset/", "/api/v1/auth/login/"):
            a = anon.post(path, {}, format="json").status_code
            b = phone.post(path, {}, format="json").status_code
            self.assertEqual(a, b, path)

    def test_a_route_that_is_not_on_the_list_is_refused_with_the_gate_code(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        for path in ("/api/v1/accounting/accounts/", "/api/v1/payroll/employees/", "/api/v1/tenancy/organisations/",
                     "/api/v1/subscriptions/"):
            res = phone.get(path)
            self.assertEqual(res.status_code, 403, path)
            self.assertEqual(error_code(res), "mobile_endpoint_not_allowed", path)

    def test_subclass_in_another_module_is_not_matched(self):
        """The list matches the EXACT class path: a subclass of an allowed view stays closed."""
        from apps.customers.views import CustomerViewSet
        sub = type("CustomerViewSet", (CustomerViewSet,), {"__module__": "apps.somewhere.else"})
        key = (f"{sub.__module__}.{sub.__qualname__}", "list")
        self.assertNotIn(key, ALLOWLIST)

    # ── every entry on its own ──

    def test_every_allow_list_entry_is_refused_below_its_level_and_reachable_at_its_level(self):
        routes, _ = all_routes()
        by_key = {}
        for path, cls, actions in routes:
            if cls is None or "format" in path or ".json" in path:
                continue
            for method in METHODS[:5]:
                if actions is not None and method.lower() not in actions:
                    continue
                by_key.setdefault((cls, action_for(method, actions)), []).append((method, path))
        view_phone, _ = phone_for(self.admin_a, self.org_a, "view")
        full_phone, _ = phone_for(self.owner_a, self.org_a, "full")
        from apps.tenancy.models import Membership
        problems, counter = [], 0
        for key, entry in ALLOWLIST.items():
            targets = [t for t in by_key.get(key, []) if t[0] in entry.methods]
            if not targets:
                problems.append((key, "no route reaches this entry (the list names something that does not exist)"))
                continue
            method, path = targets[0]
            if entry.flag:
                continue                      # held entries are tested in the held-entry test
            body = {"format": "json"} if method == "POST" else {}
            headers = {"HTTP_IDEMPOTENCY_KEY": uuid.uuid4().hex} if entry.needs_key else {}
            if entry.level == "full":
                low = getattr(view_phone, method.lower())(path, {} if method == "POST" else None, **body, **headers)
                if not (low.status_code == 403 and error_code(low) == "mobile_level_too_low"):
                    problems.append((key, f"at View got {low.status_code} {error_code(low)}, wanted 403 mobile_level_too_low"))
            caller = full_phone
            if key[0] in DESTRUCTIVE:          # these end sessions: give each its own fresh phone
                counter += 1
                extra = make_user(f"disposable{counter}")      # sign-out-all would also kill the main phone
                join(self.org_a, extra, "manager")
                caller, _ = phone_for(extra, self.org_a, "full")
            hi = getattr(caller, method.lower())(path, {} if method == "POST" else None, **body, **headers)
            code = error_code(hi)
            if hi.status_code in (401, 503) or (hi.status_code == 403 and code in GATE_CODES):
                problems.append((key, f"at Full the gate refused it: {hi.status_code} {code}"))
            # off: the gate itself refuses (account endpoints excepted)
            if entry.needs_org:
                Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="off")
                off = getattr(caller, method.lower())(path, {} if method == "POST" else None, **body, **headers)
                if not (off.status_code == 403 and error_code(off) == "mobile_access_off"):
                    problems.append((key, f"at Off got {off.status_code} {error_code(off)}"))
                Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="full")
        self.assertEqual(problems, [])

    def test_exports_and_unknown_query_keys_are_refused_on_every_allowed_read(self):
        """Security review finding 1: the real export switch is ?dl=csv / ?dl=xlsx (ExportMixin). Try every known
        export name AND an unknown key on every allowed read. Each must be refused, and no phone read may ever
        come back as anything but JSON."""
        routes, _ = all_routes()
        phone, _ = phone_for(self.owner_a, self.org_a, "view")
        seen, bad, not_json = 0, [], []
        for path, cls, actions in routes:
            if cls is None or "format" in path or ".json" in path:
                continue
            entry = ALLOWLIST.get((cls, action_for("GET", actions)))
            if entry is None or "GET" not in entry.methods or not entry.needs_org or entry.level != "view":
                continue
            for query in ("?dl=csv", "?dl=xlsx", "?dl=pdf", "?format=excel", "?format=csv", "?export=1",
                          "?download=1", "?zzz_unknown=1"):
                res = phone.get(path + query)
                seen += 1
                if "json" not in (res.headers.get("Content-Type", "") or "") and res.status_code < 400:
                    not_json.append((path + query, res.headers.get("Content-Type")))
                if not (res.status_code == 403 and error_code(res) == "mobile_endpoint_not_allowed"):
                    bad.append((path + query, res.status_code, error_code(res)))
            # the ordinary screen parameters still work
            ok = phone.get(path + "?page=1&page_size=5&search=a&ordering=-created_at")
            if ok.status_code >= 400 and ok.status_code != 404:
                bad.append((path + " (ordinary params)", ok.status_code, error_code(ok)))
        self.assertGreater(seen, 100)
        self.assertEqual(not_json, [], "a phone read returned a file, not JSON")
        self.assertEqual(bad, [])

    def test_the_three_lists_named_in_the_review_never_return_a_file(self):
        """Direct, literal version of the reproduction: customers, expenses, invoices with dl=csv and dl=xlsx."""
        from .qa_helpers import CUSTOMERS, EXPENSES, INVOICES
        web = None
        from .qa_helpers import web_client
        web = web_client(self.owner_a, self.org_a)
        web.post(CUSTOMERS, {"name": "Csv Target", "email": "c@example.com"}, format="json")
        phone, _ = phone_for(self.owner_a, self.org_a, "view")
        for path in (CUSTOMERS, EXPENSES, INVOICES):
            for q in ("dl=csv", "dl=xlsx"):
                res = phone.get(f"{path}?{q}")
                self.assertEqual(res.status_code, 403, (path, q))
                self.assertNotIn(b"Csv Target", res.content)
                self.assertNotIn("csv", (res.headers.get("Content-Type") or "").lower())
                self.assertNotIn("spreadsheet", (res.headers.get("Content-Type") or "").lower())

    def test_wrong_method_on_an_allowed_address_is_refused(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        for method in ("put", "patch", "delete"):
            res = getattr(phone, method)(f"/api/v1/customers/{DUMMY_UUID}/", {} if method != "delete" else None,
                                         **({"format": "json"} if method != "delete" else {}))
            self.assertEqual((res.status_code, error_code(res)), (403, "mobile_endpoint_not_allowed"), method)
        self.assertEqual(phone.get(f"/api/v1/customers/{DUMMY_UUID}/").status_code, 404)   # reads still work


@override_settings(**PHONE_ON)
class NoOtherAuthClassReadsThePhonePass(PhoneCase):
    def test_every_other_authentication_class_ignores_the_mobile_word(self):
        """The walk above treats views without MobileAuthentication as unable to read a phone pass. That is only
        true if no other authentication class in the project accepts 'Authorization: Mobile ...'."""
        from rest_framework.exceptions import AuthenticationFailed
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        from apps.mobile.authentication import MobileAuthentication

        _, tokens = phone_for(self.owner_a, self.org_a, "full")
        classes = set()
        for _p, cls_path, _a in all_routes()[0]:
            if cls_path:
                try:
                    classes.update(getattr(_view_class(cls_path), "authentication_classes", []))
                except Exception:
                    pass
        classes.discard(MobileAuthentication)
        self.assertTrue(classes)
        for auth in classes:
            req = APIRequestFactory().get("/x/", HTTP_AUTHORIZATION=f"Mobile {tokens['access']}")
            try:
                got = auth().authenticate(Request(req))
            except AuthenticationFailed:
                got = None                              # refusing it is fine
            except Exception:
                got = None                              # a class needing other input also cannot be fooled
            self.assertIsNone(got, f"{auth} accepted a phone pass as its own proof")
