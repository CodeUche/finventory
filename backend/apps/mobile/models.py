"""
Phone sessions and refresh passes.

These tables belong to a PERSON, not a business (the same shape as
authentication.OfflineVerifier): one person can use the phone app for several
businesses, and what a phone may do in a business is decided on every request
from Membership.mobile_level, never from anything stored here. They hold no
business data.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class MobileSession(models.Model):
    """One signed-in phone. Created by a full sign-in, ends by sign-out, revoke or the 30-day limit."""

    class Platform(models.TextChoices):
        ANDROID = "android", "Android"
        IOS = "ios", "iPhone"

    class State(models.TextChoices):
        ACTIVE = "active", "Active"
        REVOKED = "revoked", "Revoked"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mobile_sessions",
    )
    # Random install id made by the app. Not an IMEI or serial number.
    device_id = models.CharField(max_length=64)
    # Display text only ("Samsung Galaxy A15"). Never trusted for any decision.
    device_name = models.CharField(max_length=100, blank=True, default="")
    platform = models.CharField(max_length=10, choices=Platform.choices)
    app_version = models.CharField(max_length=20, blank=True, default="")

    # Time of the FULL sign-in. The 30-day limit counts from here and never moves.
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    absolute_expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)
    # Only the latest address, overwritten each time (no history).
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    # User.token_version at sign-in; a password change moves the user's number and ends the session.
    user_token_version = models.PositiveIntegerField(default=0)

    state = models.CharField(max_length=10, choices=State.choices, default=State.ACTIVE, db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_reason = models.CharField(max_length=40, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "state"])]

    def __str__(self):
        return f"{self.user_id} / {self.platform} / {self.state}"

    @property
    def is_usable(self) -> bool:
        return self.state == self.State.ACTIVE and self.absolute_expires_at > timezone.now()


class MobileRefreshToken(models.Model):
    """One refresh pass ever issued. Only a hash is stored; the pass itself is shown once."""

    class State(models.TextChoices):
        ACTIVE = "active", "Active"
        USED = "used", "Used (swapped for a newer one)"
        SUPERSEDED = "superseded", "Superseded (retired unused after a lost reply)"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(MobileSession, on_delete=models.CASCADE, related_name="refresh_tokens")
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(db_index=True)
    state = models.CharField(max_length=12, choices=State.choices, default=State.ACTIVE)
    used_at = models.DateTimeField(null=True, blank=True)
    successor = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="predecessors",
    )
    # A used pass may be replayed ONCE inside the grace window (lost reply on a bad network).
    grace_used = models.BooleanField(default=False)

    class Meta:
        constraints = [
            # At most one live refresh pass per phone session.
            models.UniqueConstraint(
                fields=["session"], condition=Q(state="active"),
                name="mobile_one_active_refresh_per_session",
            ),
        ]


class MobileDailyTotal(models.Model):
    """What one person has sold or collected on a phone in one business on one Lagos day.
    Written inside the same transaction as the sale or payment, so a refused or rolled-back
    write never counts, and read under a row lock so two phones cannot both slip under the cap."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    organisation = models.ForeignKey("tenancy.Organisation", on_delete=models.CASCADE, related_name="+")
    day = models.DateField()
    total = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    entries = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "organisation", "day"],
                                               name="mobile_one_daily_total_per_person_business_day")]


from .account_models import AccountDeletionRequest  # noqa: E402,F401
