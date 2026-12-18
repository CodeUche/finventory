"""Step 1: Membership.mobile_level exists, defaults to off, and survives old-code inserts."""

import uuid

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from apps.tenancy.models import Membership

from .build_helpers import add_member, make_org, make_user


class MembershipMobileLevelTest(TestCase):
    def test_owner_membership_starts_off(self):
        owner = make_user("ada")
        org = make_org("Ada Shop", owner)
        m = Membership.objects.get(user=owner, organisation=org)
        self.assertEqual(m.mobile_level, "off")

    def test_new_member_defaults_to_off(self):
        owner = make_user("boss")
        org = make_org("Boss Shop", owner)
        staff = make_user("tunde")
        m = Membership.objects.create(organisation=org, user=staff, role="staff")
        self.assertEqual(Membership.objects.get(pk=m.pk).mobile_level, "off")

    def test_levels_can_be_stored(self):
        owner = make_user("boss2")
        org = make_org("Boss2 Shop", owner)
        for who, level in (("a1", "off"), ("a2", "view"), ("a3", "full")):
            m = add_member(org, make_user(who), "staff", level)
            self.assertEqual(Membership.objects.get(pk=m.pk).mobile_level, level)

    def test_choices_are_exactly_off_view_full(self):
        self.assertEqual(
            [c[0] for c in Membership.MobileLevel.choices], ["off", "view", "full"],
        )

    def test_insert_that_does_not_name_the_column_gets_off(self):
        """Old code (during a rolling deploy) inserts without the new column. The database
        default must make that valid and give 'off'."""
        owner = make_user("boss3")
        org = make_org("Boss3 Shop", owner)
        other = make_user("late")
        now = timezone.now()
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO tenancy_membership "
                "(id, user_id, organisation_id, role, is_active, granted_scope, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [uuid.uuid4().hex if connection.vendor == "sqlite" else str(uuid.uuid4()), other.pk.hex if connection.vendor == "sqlite" else str(other.pk),
                 org.pk.hex if connection.vendor == "sqlite" else str(org.pk),
                 "staff", True, "", now, now],
            )
        self.assertEqual(
            Membership.objects.get(user=other, organisation=org).mobile_level, "off",
        )
