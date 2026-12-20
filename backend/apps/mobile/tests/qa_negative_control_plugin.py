"""
Negative-control plugin (QA). Loaded ONLY by test_qa_negative_control.py, in a child pytest process, with
`-p apps.mobile.tests.qa_negative_control_plugin` and QA_NEGATIVE_CONTROL=<name>.

It breaks ONE rule in memory (a monkeypatch inside that child process) so the test that guards the rule
must go red. Nothing on disk is edited and nothing is left behind: the patch dies with the child process.
"""

import os

import pytest


def _patch(name):
    from apps.mobile import authentication as auth
    from apps.mobile import models as mobile_models

    if name == "allowlist_open":
        # deny-by-default gone: any view the router resolved counts as allowed
        from apps.mobile.allowlist import Entry, PASS_THROUGH
        everything = Entry(level="view", methods=frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"}),
                           output=PASS_THROUGH, needs_org=True)
        auth.MobileAuthentication._entry_for = lambda self, request: everything
    elif name == "level_ignored":
        # View behaves like Full
        auth._LEVEL_RANK = {"off": 0, "view": 2, "full": 2}
    elif name == "marker_on_drf_request_only":
        original = auth.MobileAuthentication._mark_used

        def only_drf(request, session):
            original(request, session)
            try:
                del request._request.mobile_session       # the review's finding 2: marker lost on the Django request
            except AttributeError:
                pass
        auth.MobileAuthentication._mark_used = staticmethod(only_drf)
    elif name == "key_not_required":
        original = auth.MobileAuthentication._write_checks

        def no_key(self, request, entry):
            import dataclasses
            return original(self, request, dataclasses.replace(entry, needs_key=False))
        auth.MobileAuthentication._write_checks = no_key
    elif name == "revocation_ignored":
        mobile_models.MobileSession.is_usable = property(lambda self: True)
    elif name == "partner_plan_allowed":
        from apps.mobile import eligibility
        eligibility.org_on_partner_plan = lambda org: False
    elif name == "fk_unchecked":
        original = auth.MobileAuthentication._write_checks

        def no_fk(self, request, entry):
            import dataclasses
            return original(self, request, dataclasses.replace(entry, fk_inputs={}))
        auth.MobileAuthentication._write_checks = no_fk
    else:
        raise RuntimeError(f"unknown negative control {name!r}")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    name = os.environ.get("QA_NEGATIVE_CONTROL")
    if name:
        _patch(name)
