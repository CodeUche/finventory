"""Staff ask for the current plan on every sign-in: no error, and no billing data either."""
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.authentication.models import User
from apps.core.tenant_context import organisation_context
from apps.tenancy.models import Membership
from apps.tenancy.services import OrganisationService

pytestmark = pytest.mark.django_db
URL = "/api/v1/subscriptions/current/"


def _user(email):
    return User.objects.create_user(email=email, password="Str0ngPass!9", first_name="A",
                                    last_name="B", is_verified=True)


def _get(user, org):
    client = APIClient()
    client.force_authenticate(user)
    return client.get(URL, HTTP_X_ORGANISATION_ID=str(org.id))


def test_staff_get_no_billing_data_and_no_error():
    owner, staff = _user("o@example.com"), _user("s@example.com")
    org = OrganisationService.create_organisation(name="Plan Ltd", owner=owner)
    with organisation_context(org.id):
        Membership.objects.create(user=staff, organisation=org, role="staff", is_active=True)

    res = _get(staff, org)
    assert res.status_code == 200
    assert set(res.data) == {"restricted", "is_expired", "plan"}
    assert res.data["restricted"] is True and res.data["is_expired"] is False
    assert set(res.data["plan"]) == {"name", "features"}
    assert set(res.data["plan"]["features"]) <= {"modules", "tax_engine"}
    assert "modules" in res.data["plan"]["features"]
    assert "price" in _get(owner, org).data["plan"]


def test_staff_are_told_when_the_plan_has_run_out():
    owner, staff = _user("o3@example.com"), _user("s3@example.com")
    org = OrganisationService.create_organisation(name="Lapsed Ltd", owner=owner)
    with organisation_context(org.id):
        Membership.objects.create(user=staff, organisation=org, role="staff", is_active=True)
        org.refresh_from_db()
        sub = org.subscription
        sub.status = "expired"
        sub.current_period_end = timezone.now() - timedelta(days=1)
        sub.save()

    assert _get(staff, org).data["is_expired"] is True


def test_someone_outside_the_business_is_still_refused():
    owner, stranger = _user("o2@example.com"), _user("x@example.com")
    org = OrganisationService.create_organisation(name="Other Plan Ltd", owner=owner)
    OrganisationService.create_organisation(name="Strangers", owner=stranger)
    assert _get(stranger, org).status_code == 403
