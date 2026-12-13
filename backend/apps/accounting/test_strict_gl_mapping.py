"""Strict GL mode: a business without a mapping is completed from its standard chart,
never guessed at, and is told by name what is still missing."""
from io import StringIO

import pytest
from django.core.management import call_command

from apps.accounting.models import Account, AccountMapping
from apps.accounting.services import (
    STRICT_GL_REQUIRED_ROLES, AccountingService, AccountMappingService,
    check_strict_gl_mode, missing_strict_gl_roles,
)
from apps.authentication.models import User
from apps.core.rls_testing import as_app_role, ensure_app_role
from apps.core.tenant_context import organisation_context
from apps.tenancy.services import OrganisationService

pytestmark = pytest.mark.django_db


def _org(name, email):
    user = User.objects.create_user(email=email, password="Str0ngPass!9", first_name="A", last_name="B")
    return OrganisationService.create_organisation(name=name, owner=user)


@pytest.fixture
def org():
    return _org("Strict Traders", "strict@example.com")


def _mapping(org):
    return AccountMapping.objects.filter(organisation=org).first()


def test_new_business_has_every_required_role(org):
    with organisation_context(org.id):
        assert missing_strict_gl_roles(_mapping(org)) == []


def test_business_with_no_mapping_is_completed_from_its_chart(org):
    with organisation_context(org.id):
        _mapping(org).delete()
        check_strict_gl_mode(org)
        m = _mapping(org)
        assert missing_strict_gl_roles(m) == []
        assert m.revenue_account.code == "4001" and m.bank_account.code == "1002"
        assert m.vat_output_account.code == "2100"


def test_renamed_system_account_still_counts(org):
    with organisation_context(org.id):
        _mapping(org).delete()
        Account.objects.filter(organisation=org, code="1002").update(name="GTBank current")
        check_strict_gl_mode(org)
        assert _mapping(org).bank_account.name == "GTBank current"


def test_a_mapping_the_business_has_worked_on_is_left_alone(org):
    with organisation_context(org.id):
        own = Account.objects.create(organisation=org, code="4500", name="My takings",
                                     account_type="revenue", account_group="revenue",
                                     normal_balance="credit")
        m = _mapping(org)
        m.revenue_account = own
        m.bank_account = None
        m.save()
        with pytest.raises(ValueError, match="Bank"):
            check_strict_gl_mode(org)
        m.refresh_from_db()
        assert m.revenue_account_id == own.id
        assert m.bank_account_id is None


def test_never_guesses_and_names_what_is_missing(org):
    with organisation_context(org.id):
        _mapping(org).delete()
        # The business's own account sits on the standard bank code.
        Account.objects.filter(organisation=org, code="1002").update(is_system=False, name="Petty float")
        with pytest.raises(ValueError) as err:
            check_strict_gl_mode(org)
        assert "Bank" in str(err.value) and "Settings > GL Mapping" in str(err.value)
        assert "Revenue" not in str(err.value)
        assert _mapping(org).bank_account_id is None


def test_empty_chart_is_refused_and_no_empty_mapping_row_is_left(org):
    with organisation_context(org.id):
        _mapping(org).delete()
        Account.objects.filter(organisation=org).update(is_active=False)
        with pytest.raises(ValueError):
            check_strict_gl_mode(org)
        assert _mapping(org) is None


def test_completion_stays_inside_the_business(org):
    other = _org("Other Traders", "other@example.com")
    with organisation_context(other.id):
        _mapping(other).delete()
    ensure_app_role()
    with as_app_role(), organisation_context(org.id):
        AccountMappingService.complete_from_seeded_chart(org)
        for role in STRICT_GL_REQUIRED_ROLES:
            assert getattr(_mapping(org), role).organisation_id == org.id
    with organisation_context(other.id):
        assert _mapping(other) is None


def test_backfill_command_is_dry_run_unless_asked_and_idempotent(org):
    with organisation_context(org.id):
        _mapping(org).delete()
    call_command("backfill_gl_mapping", stdout=StringIO())
    with organisation_context(org.id):
        assert _mapping(org) is None
    call_command("backfill_gl_mapping", "--apply", stdout=StringIO())
    out = StringIO()
    call_command("backfill_gl_mapping", "--apply", stdout=out)
    with organisation_context(org.id):
        assert missing_strict_gl_roles(_mapping(org)) == []
    assert "Affected: 0." in out.getvalue()
