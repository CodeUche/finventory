"""Rights are judged on the business being changed, not the one in the header."""

from unittest import skipUnless

from django.core.files.base import ContentFile
from django.test import TestCase

from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role, rls_available
from apps.messaging.models import Conversation, ConversationParticipant, MessageAttachment
from apps.subscriptions.models import Plan
from apps.tenancy.models import Invitation, Membership, ModulePermission, Organisation
from apps.tenancy.services import OrganisationService

from .test_partner_screens_under_rls import T, APIClient, make_org, make_user, member

M = f"{T}/memberships"


def client(user, org):
    api = APIClient()
    api.force_authenticate(user)
    api.credentials(HTTP_X_ORGANISATION_ID=str(org.id))
    return api


def membership(org, user):
    _set_org(str(org.id))
    row = Membership.objects.filter(organisation=org, user=user).first()
    _set_org(SENTINEL)
    return row


class HeaderVersusUrlTest(TestCase):
    """The reported hole: owner of A, only a viewer at B."""

    def setUp(self):
        self.attacker = make_user("attacker")
        self.victim = make_user("victim")
        self.a = make_org("A Ltd", self.attacker)
        self.b = make_org("B Ltd", self.victim)
        _set_org(str(self.b.id))
        member(self.b, self.attacker, "viewer")
        _set_org(SENTINEL)

    def test_cannot_invite_into_the_other_business(self):
        with as_app_role():
            res = client(self.attacker, self.a).post(
                f"{T}/organisations/{self.b.id}/invite/",
                {"email": "mule@example.com", "role": "admin"}, format="json")
        self.assertEqual(res.status_code, 403, res.content)

    def test_cannot_read_the_other_business_team_screens(self):
        for path in ("list_invitations", "email_config", "partner_access", "entities", "partner_requests"):
            with as_app_role():
                res = client(self.attacker, self.a).get(f"{T}/organisations/{self.b.id}/{path}/")
            self.assertIn(res.status_code, (403, 404), f"{path}: {res.status_code}")


class MemberRightsTest(TestCase):
    def setUp(self):
        self.owner = make_user("boss")
        self.admin = make_user("admin")
        self.viewer = make_user("viewer")
        self.org = make_org("Shop", self.owner)
        _set_org(str(self.org.id))
        member(self.org, self.admin, "admin")
        member(self.org, self.viewer, "viewer")
        _set_org(SENTINEL)

    def patch_org(self, user, data):
        with as_app_role():
            return client(user, self.org).patch(f"{T}/organisations/{self.org.id}/", data, format="json")

    def test_viewer_cannot_change_company_details(self):
        res = self.patch_org(self.viewer, {"name": "Hijacked", "tax_id": "999"})
        self.assertEqual(res.status_code, 403, res.content)
        self.assertEqual(Organisation.objects.get(id=self.org.id).name, "Shop")

    def test_member_ticked_for_settings_can(self):
        row = membership(self.org, self.viewer)
        _set_org(str(self.org.id))
        ModulePermission.objects.create(membership=row, module="settings", access_level="edit")
        _set_org(SENTINEL)
        res = self.patch_org(self.viewer, {"phone": "0800"})
        self.assertEqual(res.status_code, 200, res.content)

    def test_parent_business_cannot_be_set_by_hand(self):
        other = make_org("Other", make_user("stranger"))
        self.patch_org(self.owner, {"parent_org": str(other.id)})
        self.assertIsNone(Organisation.objects.get(id=self.org.id).parent_org_id)

    def test_admin_cannot_make_a_second_owner_with_put(self):
        row = membership(self.org, self.viewer)
        with as_app_role():
            res = client(self.admin, self.org).put(f"{M}/{row.id}/", {"role": "owner"}, format="json")
        self.assertEqual(res.status_code, 403, res.content)
        self.assertEqual(membership(self.org, self.viewer).role, "viewer")

    def test_admin_cannot_remove_or_switch_off_the_owner(self):
        row = membership(self.org, self.owner)
        with as_app_role():
            off = client(self.admin, self.org).patch(f"{M}/{row.id}/", {"is_active": False}, format="json")
            gone = client(self.admin, self.org).delete(f"{M}/{row.id}/")
        self.assertEqual((off.status_code, gone.status_code), (403, 403))
        self.assertTrue(membership(self.org, self.owner).is_active)

    def test_memberships_cannot_be_posted_directly(self):
        with as_app_role():
            res = client(self.admin, self.org).post(f"{M}/", {"role": "owner"}, format="json")
        self.assertEqual(res.status_code, 405, res.content)

    def test_accepting_an_invitation_never_demotes_the_owner(self):
        _set_org(str(self.org.id))
        invite = Invitation.objects.create(
            organisation=self.org, email=self.owner.email, role="viewer", invited_by=self.admin,
            expires_at=self.org.created_at.replace(year=self.org.created_at.year + 1))
        OrganisationService.accept_invitation(invite, self.owner)
        self.assertEqual(Membership.objects.get(organisation=self.org, user=self.owner).role, "owner")

    @skipUnless(rls_available(), "the business lookup uses Postgres-only SQL")
    def test_viewer_cannot_choose_the_plan(self):
        plan = Plan.objects.filter(slug="free").first()
        with as_app_role():
            by_header = client(self.viewer, self.org).post(
                "/api/v1/subscriptions/start-trial/", {"plan_id": str(plan.id)}, format="json")
            api = APIClient()
            api.force_authenticate(self.viewer)
            by_body = api.post("/api/v1/subscriptions/start-trial/",
                               {"plan_id": str(plan.id), "org_id": str(self.org.id)}, format="json")
        self.assertEqual((by_header.status_code, by_body.status_code), (403, 403))

    @skipUnless(rls_available(), "the business lookup uses Postgres-only SQL")
    def test_owner_can_still_choose_the_plan_without_a_header(self):
        plan = Plan.objects.filter(slug="free").first()
        api = APIClient()
        api.force_authenticate(self.owner)
        with as_app_role():
            res = api.post("/api/v1/subscriptions/start-trial/",
                           {"plan_id": str(plan.id), "org_id": str(self.org.id)}, format="json")
        self.assertEqual(res.status_code, 200, res.content)

    def test_attachment_needs_the_business_it_belongs_to(self):
        other = make_org("Elsewhere", self.viewer)
        _set_org(str(self.org.id))
        talk = Conversation.objects.create(organisation=self.org, created_by=self.owner)
        ConversationParticipant.objects.create(organisation=self.org, conversation=talk, user=self.viewer)
        file = MessageAttachment.objects.create(
            organisation=self.org, conversation=talk, file=ContentFile(b"secret", name="s.txt"))
        Membership.objects.filter(organisation=self.org, user=self.viewer).update(is_active=False)
        _set_org(SENTINEL)
        res = client(self.viewer, other).get(f"/api/v1/messaging/attachments/{file.id}/download/")
        self.assertEqual(res.status_code, 404)
