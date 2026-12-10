"""Staff ask for the current plan on every sign-in: no error, and no billing data either."""
import pytest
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
    assert res.data == {"restricted": True}
    assert "plan" in _get(owner, org).data


def test_someone_outside_the_business_is_still_refused():
    owner, stranger = _user("o2@example.com"), _user("x@example.com")
    org = OrganisationService.create_organisation(name="Other Plan Ltd", owner=owner)
    OrganisationService.create_organisation(name="Strangers", owner=stranger)
    assert _get(stranger, org).status_code == 403
