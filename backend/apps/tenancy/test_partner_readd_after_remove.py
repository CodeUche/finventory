"""
After a client is removed (by the partner or by the owner), either side can
start the connection again. The old link and the old approved request must not
block it.
"""
from apps.core.middleware import SENTINEL, _set_org
from apps.tenancy.models import PartnerAccessRequest, PartnerClientLink
from apps.tenancy.test_partner_screens_under_rls import T, Base


class ReaddAfterRemoval(Base):
    def _connect(self):
        """Partner asks, owner approves. Returns the partner's link id."""
        res = self.call("post", f"{T}/partner/request-access/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(res.status_code, 201, res.data)
        base = f"{T}/organisations/{self.a.id}"
        reqs = self.call("get", f"{base}/partner-requests/", user=self.owner_a, org=self.a)
        res = self.call("post", f"{base}/partner-requests/{reqs.data[0]['id']}/approve/", user=self.owner_a, org=self.a)
        self.assertEqual(res.status_code, 200, res.data)
        links = self.call("get", f"{base}/partner-access/", user=self.owner_a, org=self.a)
        return links.data[0]["id"]

    def _statuses(self):
        _set_org(str(self.a.id))
        try:
            return list(PartnerAccessRequest.objects.filter(organisation=self.a).values_list("status", flat=True))
        finally:
            _set_org(SENTINEL)

    def test_partner_removes_then_partner_can_ask_again(self):
        self._connect()
        mine = self.call("get", f"{T}/partner/clients/")
        res = self.call("delete", f"{T}/partner/{mine.data[0]['id']}/clients/")
        self.assertEqual(res.status_code, 204)
        self.assertNotIn("approved", self._statuses())
        again = self.call("post", f"{T}/partner/request-access/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(again.status_code, 201, again.data)

    def test_partner_removes_then_owner_can_invite_again(self):
        self._connect()
        mine = self.call("get", f"{T}/partner/clients/")
        self.call("delete", f"{T}/partner/{mine.data[0]['id']}/clients/")
        res = self.call("post", f"{T}/organisations/{self.a.id}/generate-partner-invite/",
                        user=self.owner_a, org=self.a, data={"partner_email": self.partner.email})
        self.assertEqual(res.status_code, 201, res.data)

    def test_owner_removes_then_owner_can_invite_again(self):
        link_id = self._connect()
        base = f"{T}/organisations/{self.a.id}"
        self.assertEqual(self.call("delete", f"{base}/partner-access/{link_id}/", user=self.owner_a, org=self.a).status_code, 204)
        res = self.call("post", f"{base}/generate-partner-invite/", user=self.owner_a, org=self.a,
                        data={"partner_email": self.partner.email})
        self.assertEqual(res.status_code, 201, res.data)

    def test_owner_removes_then_partner_can_ask_again(self):
        link_id = self._connect()
        base = f"{T}/organisations/{self.a.id}"
        self.call("delete", f"{base}/partner-access/{link_id}/", user=self.owner_a, org=self.a)
        again = self.call("post", f"{T}/partner/request-access/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(again.status_code, 201, again.data)

    def test_old_data_already_stuck_is_also_freed(self):
        """A request left 'approved' next to a switched-off link (data made before the fix)."""
        self._connect()
        _set_org(str(self.a.id))
        PartnerClientLink.objects.filter(organisation=self.a).update(is_active=False)
        _set_org(SENTINEL)
        again = self.call("post", f"{T}/partner/request-access/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(again.status_code, 201, again.data)
        res = self.call("post", f"{T}/organisations/{self.a.id}/generate-partner-invite/",
                        user=self.owner_a, org=self.a, data={"partner_email": self.partner.email})
        self.assertEqual(res.status_code, 201, res.data)

    def test_still_blocked_while_access_is_active(self):
        self._connect()
        again = self.call("post", f"{T}/partner/request-access/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(again.status_code, 400)
        res = self.call("post", f"{T}/organisations/{self.a.id}/generate-partner-invite/",
                        user=self.owner_a, org=self.a, data={"partner_email": self.partner.email})
        self.assertEqual(res.status_code, 400)
