"""
Account deletion requests for phone users (kept in their own file so the phone models file stays small).

One row per request. The person is signed out and locked out the moment they ask; 30 days later the
person (not the business records) is anonymised. See apps/mobile/account.py.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class AccountDeletionRequest(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "Waiting out the 30 days"
        CANCELLED = "cancelled", "Cancelled by support"
        DONE = "done", "Person anonymised"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="deletion_requests")
    requested_at = models.DateTimeField(default=timezone.now)
    scheduled_for = models.DateTimeField(db_index=True)
    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING, db_index=True)
    # Names of businesses where this person was the only active owner (kept, not deleted).
    sole_owner_of = models.JSONField(default=list, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-requested_at"]
        constraints = [
            models.UniqueConstraint(fields=["user"], condition=Q(state="pending"),
                                    name="mobile_one_pending_deletion_per_user"),
        ]


class AccountDeletionCode(models.Model):
    """The emailed 6-digit code that confirms a deletion when the person has no 2-step.
    Single use, 15 minutes, 5 wrong guesses. Only a keyed hash is stored."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="deletion_codes")
    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(default=timezone.now)
    used = models.BooleanField(default=False)
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]
