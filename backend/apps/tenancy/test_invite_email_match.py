"""A team invitation can only be used by the email address it was sent to."""
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.authentication.models import User
from apps.core.tenant_context import organisation_context
from apps.tenancy.models import Invitation, Membership
from apps.tenancy.services import OrganisationService

pytestmark = pytest.mark.django_db
URL = "/api/v1/tenancy/organisations/accept_invitation/"


def _user(email):
    return User.objects.create_user(email=email, password="Str0ngPass!9", first_name="A",
                                    last_name="B", is_verified=True)


@pytest.fixture
def invite():
    owner = _user("boss@example.com")
    org = OrganisationService.create_organisation(name="Inviting Ltd", owner=owner)
    with organisation_context(org.id):
        return Invitation.objects.create(
            organisation=org, email="New.Starter@Example.com", role="staff", invited_by=owner,
            expires_at=timezone.now() + timedelta(days=1), token=uuid.uuid4())


def _accept(user, invite):
    client = APIClient()
    client.force_authenticate(user)
    return client.post(URL, {"token": str(invite.token)}, format="json")


def test_another_account_is_refused_and_the_invitation_stays_usable(invite):
    stranger = _user("someone.else@example.com")
    res = _accept(stranger, invite)
    assert res.status_code == 400
    assert res.data["error"]["code"] == "email_mismatch"
    assert "someone.else@example.com" in res.data["error"]["message"]
    with organisation_context(invite.organisation_id):
        invite.refresh_from_db()
        assert invite.is_consumed is False
        assert not Membership.objects.filter(user=stranger, organisation=invite.organisation).exists()

    right = _user("new.starter@example.com")        # new account, different letter case
    assert _accept(right, invite).status_code == 200
    with organisation_context(invite.organisation_id):
        assert Membership.objects.filter(user=right, organisation=invite.organisation).exists()
