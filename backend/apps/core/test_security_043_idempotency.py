"""
Security findings F9 and F10: idempotency records.

F9:  a daily task deletes records that expired more than an hour ago; fresh ones are kept.
F10: the stored key is a hash, so a long key from a client can never overflow the 256-character column,
     and the client's own text is not kept in the table.
"""
import hashlib
from datetime import timedelta

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from apps.core.idempotency import scoped_key
from apps.core.models import IdempotencyRecord
from apps.sales.test_security_round import URL, LedgerBase


class PurgeTests(TestCase):
    def make(self, hours_from_now, status=201):
        import uuid
        return IdempotencyRecord.objects.create(
            user_id=uuid.uuid4(), key=f"k{hours_from_now}", response_body="{}", response_status=status,
            expires_at=timezone.now() + timedelta(hours=hours_from_now))

    def test_old_records_go_and_current_ones_stay(self):
        old, grace, live, stuck = self.make(-30), self.make(-0.5), self.make(5), self.make(-48, status=0)
        from apps.core.tasks import purge_expired_idempotency_records
        res = purge_expired_idempotency_records.apply().get()
        self.assertEqual(res, 2)
        left = set(IdempotencyRecord.objects.values_list("id", flat=True))
        self.assertEqual(left, {grace.id, live.id})

    def test_it_is_on_the_daily_schedule(self):
        tasks = {v["task"] for v in settings.CELERY_BEAT_SCHEDULE.values()}
        self.assertIn("core.purge_expired_idempotency_records", tasks)


class HashedKeyTests(TestCase):
    def test_a_very_long_key_and_action_still_fit_the_column(self):
        raw = "x" * 250
        key = scoped_key("a-very-long-action-name:create:something", "11111111-1111-1111-1111-111111111111", raw,
                         "22222222-2222-2222-2222-222222222222")
        self.assertLessEqual(len(key), 256)
        self.assertNotIn(raw, key)
        self.assertIn(hashlib.sha256(raw.encode()).hexdigest(), key)

    def test_the_same_key_gives_the_same_stored_key_and_different_keys_differ(self):
        a = scoped_key("act", "o", "k1", "u")
        self.assertEqual(a, scoped_key("act", "o", "k1", "u"))
        self.assertNotEqual(a, scoped_key("act", "o", "k2", "u"))
        self.assertNotEqual(a, scoped_key("act", "o2", "k1", "u"))


class LongKeyEndToEnd(LedgerBase):
    def post(self, key):
        return self.api.post(URL, self.payload(), format="json", HTTP_IDEMPOTENCY_KEY=key)

    def test_a_200_character_key_is_honoured_and_replays(self):
        key = "z" * 200
        first = self.post(key)
        self.assertEqual(first.status_code, 201, getattr(first, "data", None))
        second = self.post(key)
        self.assertEqual(str(second.data["id"]), str(first.data["id"]))
        row = IdempotencyRecord.objects.get()
        self.assertNotIn(key, row.key)
