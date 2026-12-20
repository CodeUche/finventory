"""
QA negative control: proof that the guard tests can actually fail.

For each rule, a child pytest process runs the guarding tests with that ONE rule broken in memory (see
qa_negative_control_plugin.py). Two things must hold:
  1. with the rule intact, the guarding tests pass (exit code 0), and
  2. with the rule broken, the named guard test goes RED (exit code 1 and its name is in the FAILED list).
Nothing is edited on disk, so no broken code can be left behind. The child processes use their own in-memory
database and never touch staging.
"""

import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

BACKEND = Path(__file__).resolve().parents[3]
HERE = "apps/mobile/tests/"

CONTROLS = {
    # control name: (test selection, a test that MUST fail when the rule is broken)
    "allowlist_open": (
        f"{HERE}test_qa_levels_and_access.py::NoMoneyEditsTest::test_real_records_survive_an_attempt_to_edit_or_delete_them_from_a_phone",
        "test_real_records_survive_an_attempt_to_edit_or_delete_them_from_a_phone"),
    "level_ignored": (
        f"{HERE}test_qa_levels_and_access.py::LevelsTest::test_view_only_reads_and_every_write_is_refused",
        "test_view_only_reads_and_every_write_is_refused"),
    "marker_on_drf_request_only": (
        f"{HERE}test_qa_writes.py::AuditMarkerTest::test_a_real_phone_request_logged_only_by_the_middleware_carries_the_marker",
        "test_a_real_phone_request_logged_only_by_the_middleware_carries_the_marker"),
    "key_not_required": (
        f"{HERE}test_qa_writes.py::IdempotencyTest::test_a_create_without_a_key_or_with_an_oversized_key_is_refused_and_saves_nothing",
        "test_a_create_without_a_key_or_with_an_oversized_key_is_refused_and_saves_nothing"),
    "revocation_ignored": (
        f"{HERE}test_qa_sessions.py::RevocationTest::test_logout_and_sign_out_all",
        "test_logout_and_sign_out_all"),
    "partner_plan_allowed": (
        f"{HERE}test_qa_sessions.py::RefusedAccountsTest::test_partner_plan_business_is_refused_on_every_request_not_only_at_sign_in",
        "test_partner_plan_business_is_refused_on_every_request_not_only_at_sign_in"),
    "fk_unchecked": (
        f"{HERE}test_qa_writes.py::CreateRulesTest::test_a_product_category_from_another_business_is_refused",
        "test_a_product_category_from_another_business_is_refused"),
}


def run_child(selection, control=None):
    env = dict(os.environ)
    env["DJANGO_SETTINGS_MODULE"] = "config.settings.testing"
    env["PYTHONPATH"] = str(BACKEND)
    env.pop("QA_NEGATIVE_CONTROL", None)
    if control:
        env["QA_NEGATIVE_CONTROL"] = control.replace("_walk", "")
    cmd = [sys.executable, "-m", "pytest", selection, "-q", "--nomigrations", "-p", "no:logging",
           "-p", "apps.mobile.tests.qa_negative_control_plugin", "-x", "--no-header"]
    return subprocess.run(cmd, cwd=BACKEND, env=env, capture_output=True, text=True, timeout=600)


class NegativeControlTest(SimpleTestCase):
    def _check(self, control):
        selection, must_fail = CONTROLS[control]
        intact = run_child(selection)
        self.assertEqual(intact.returncode, 0, f"guard test is not green with the rule intact:\n{(intact.stdout + intact.stderr)[-1500:]}")
        broken = run_child(selection, control)
        self.assertEqual(broken.returncode, 1, f"guard test stayed GREEN with the rule removed ({control}):\n{broken.stdout[-1500:]}")
        self.assertIn("FAILED", broken.stdout)
        self.assertIn(must_fail, broken.stdout)

    def test_open_allow_list_makes_the_edit_and_delete_guard_go_red(self):
        self._check("allowlist_open")

    def test_ignoring_the_level_makes_the_view_only_guard_go_red(self):
        self._check("level_ignored")

    def test_losing_the_marker_on_the_django_request_makes_the_audit_guard_go_red(self):
        self._check("marker_on_drf_request_only")

    def test_dropping_the_key_requirement_makes_the_idempotency_guard_go_red(self):
        self._check("key_not_required")

    def test_ignoring_revocation_makes_the_sign_out_guard_go_red(self):
        self._check("revocation_ignored")

    def test_forgetting_the_partner_plan_check_makes_the_partner_guard_go_red(self):
        self._check("partner_plan_allowed")

    def test_skipping_the_foreign_key_check_makes_the_cross_business_guard_go_red(self):
        self._check("fk_unchecked")


import pytest as _pytest  # noqa: E402

pytestmark = _pytest.mark.skip(
    reason="Stale: written for phone record creation (customers, products, expenses), which the phone server now keeps read-only. Rewrite before using as a gate."
)
