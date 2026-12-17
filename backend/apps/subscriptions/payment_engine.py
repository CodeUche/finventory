"""
PaymentEngine — single money-movement code path for everything Audity itself
charges through its own (platform-level) Paystack account.

Why one engine instead of two parallel services (subscription billing +
integration marketplace billing): a payment pipeline is security-sensitive
surface (amount verification, org-ownership verification, idempotent
webhook handling, refund handling). Two independently-maintained copies of
that logic drift — a fix applied to one silently doesn't reach the other.
Here there is exactly one `initiate` / `activate` / `handle_refund_webhook`
code path; what differs per payment "kind" (subscription vs. integration
purchase) is only what a *successful* or *refunded* payment grants, which is
isolated into small `PaymentKindHandler` strategies.

Row-locking (`select_for_update`) on the `PaymentHistory` row in `activate`
is the primary defense against the webhook delivery and the browser-return
`verify-payment` poll racing each other for the same reference — whichever
gets the lock first does the real Paystack verification + grant; the other
sees `status == SUCCEEDED` and returns immediately as a no-op.
"""

import logging
import uuid
from decimal import Decimal
from datetime import timedelta

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (
    IntegrationProduct,
    OrganisationIntegrationEntitlement,
    PaymentHistory,
    Plan,
    Subscription,
)

logger = logging.getLogger(__name__)

_PAYSTACK_API = "https://api.paystack.co"

# A second click inside this window reuses the first checkout (same reference).
_REUSE_WINDOW = timedelta(minutes=2)
# Paystack says it is still processing (e.g. a bank transfer): refuse a new
# attempt for this long before giving up on the old one.
_LIVE_MAX_AGE = timedelta(minutes=15)
# No PENDING row outlives this: after it we stop reopening the old checkout
# and, unless Paystack says it was paid, start a new one.
_REUSE_LIMIT = timedelta(hours=24)
# Description prefix on a FAILED row where Paystack took the money but we could
# not grant the purchase. Blocks a second charge until support resolves it
# (re-verifying the reference successfully, or refunding it).
_NEEDS_SUPPORT = "NEEDS SUPPORT: "
_MAX_STALE_PASSES = 5


class PaymentInProgress(ValueError):
    """An earlier payment for the same purchase is still in flight."""
    code = "payment_in_progress"


class PaymentAlreadyCompleted(ValueError):
    """The earlier payment actually succeeded; nothing more to charge."""
    code = "payment_already_completed"


class PaymentNeedsSupport(ValueError):
    """Money was received but the purchase could not be granted."""
    code = "payment_needs_support"


def _support_error(reference: str) -> PaymentNeedsSupport:
    return PaymentNeedsSupport(
        "We received your payment but could not switch on your purchase automatically. "
        f"Please do not pay again. Contact support and quote reference {reference}."
    )


def _already_completed() -> PaymentAlreadyCompleted:
    return PaymentAlreadyCompleted(
        "Your payment already went through, so you have not been charged again. "
        "Your purchase is now active."
    )


def _checkout_data(payment: PaymentHistory, user_email: str) -> dict:
    return {
        "authorization_url": payment.checkout_url,
        "reference": payment.provider_payment_id,
        "access_code": payment.checkout_access_code,
        "public_key": getattr(settings, "PAYSTACK_PUBLIC_KEY", ""),
        "amount_kobo": int(payment.expected_amount * 100),
        "email": user_email,
    }


def _unused_credit(sub: Subscription) -> Decimal:
    """
    Partner commission credit already deducted from the ledger for this
    subscription but not yet used. The next checkout must charge the price
    less this amount.

    Used up only by a successful payment row created after the credit was
    applied (a discounted checkout, or the row a credit-only renewal writes).
    Moving to the free plan, a staff grant, or an older full-price checkout
    paid from a forgotten tab do not use it.
    """
    from apps.tenancy.models import CommissionLedger  # local import avoids a cycle

    entry = CommissionLedger.objects.filter(
        applied_to_sub=sub, event_type=CommissionLedger.EventType.CREDIT_APPLIED,
    ).order_by("-created_at").first()
    if entry is None:
        return Decimal("0")
    if PaymentHistory.objects.filter(
        subscription=sub, created_at__gte=entry.created_at,
        status__in=[
            PaymentHistory.Status.SUCCEEDED,
            PaymentHistory.Status.REFUNDED,
            PaymentHistory.Status.PARTIALLY_REFUNDED,
        ],
    ).exists():
        return Decimal("0")
    return (-entry.commission_amount).quantize(Decimal("0.01"))


def _get_sub(organisation):
    """Safe accessor for org.subscription — returns None if FK points to deleted row."""
    try:
        return organisation.subscription
    except Exception:
        return None


def _secret_key() -> str:
    key = getattr(settings, "PAYSTACK_SECRET_KEY", "")
    if not key:
        raise ValueError("PAYSTACK_SECRET_KEY is not configured in settings.")
    return key


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {_secret_key()}",
        "Content-Type": "application/json",
    }


# ── Per-kind strategies: what a success/refund grants ───────────────────────

class PaymentKindHandler:
    def apply_success(self, payment: PaymentHistory) -> None:
        raise NotImplementedError

    def apply_refund(self, payment: PaymentHistory, full: bool) -> None:
        raise NotImplementedError


class SubscriptionHandler(PaymentKindHandler):
    """
    Wraps the existing subscription-activation logic (status -> ACTIVE,
    period dates, onboarding flag, partner-profile provisioning, commission
    crediting). This is a straight port of
    PaystackSubscriptionService._activate_subscription, minus the
    plan-resolution step (the caller has already resolved/attached the plan
    onto payment.subscription or via payment metadata — see PaymentEngine.activate).
    """

    def apply_success(self, payment: PaymentHistory) -> None:
        from .services import PaystackSubscriptionService  # local import avoids a cycle

        organisation = payment.organisation
        plan = payment._resolved_plan  # set by PaymentEngine.activate before calling us
        reference = payment.provider_payment_id
        amount_kobo = int(payment.amount * 100)

        sub = PaystackSubscriptionService._activate_subscription(
            organisation, plan, reference, amount_kobo,
        )
        # Point this PaymentHistory row at the real Subscription row now that
        # it exists (it may have been created inside _activate_subscription).
        if payment.subscription_id != sub.id:
            payment.subscription = sub
            payment.save(update_fields=["subscription"])

    def apply_refund(self, payment: PaymentHistory, full: bool) -> None:
        # Subscription refunds don't currently reverse plan activation —
        # access is governed by Subscription.status/period dates set via the
        # normal cancel flow, not by PaymentHistory.status. Log for visibility;
        # a human/ops decision is required to also cancel the subscription.
        logger.warning(
            "Refund recorded for subscription payment ref=%s full=%s — subscription "
            "status is NOT automatically changed; cancel manually if required.",
            payment.provider_payment_id, full,
        )


class IntegrationHandler(PaymentKindHandler):
    def apply_success(self, payment: PaymentHistory) -> None:
        entitlement = payment.integration_entitlement
        entitlement.status = OrganisationIntegrationEntitlement.Status.ACTIVE
        entitlement.purchased_at = timezone.now()
        entitlement.save(update_fields=["status", "purchased_at", "updated_at"])

    def apply_refund(self, payment: PaymentHistory, full: bool) -> None:
        entitlement = payment.integration_entitlement
        if full:
            entitlement.status = OrganisationIntegrationEntitlement.Status.REVOKED
            entitlement.revoked_at = timezone.now()
            entitlement.revoked_reason = "refunded"
            entitlement.save(update_fields=["status", "revoked_at", "revoked_reason", "updated_at"])
        else:
            # A partial refund must never auto-revoke a boolean entitlement —
            # the org still paid for (and should still have) the integration.
            logger.warning(
                "Partial refund on integration payment ref=%s (entitlement=%s) — "
                "entitlement left ACTIVE; no automatic action taken.",
                payment.provider_payment_id, entitlement.id,
            )


class ConnectorAddonHandler(PaymentKindHandler):
    """
    Activates/renews a ConnectorAddonSubscription (apps.connectors) — the
    ₦4,500/connector/month recurring add-on purchased once an org exceeds
    its plan's connector quota (see apps.connectors.services.
    ConnectorConnectionService.start_connect_session). Mirrors
    SubscriptionHandler's period-rolling logic (status -> ACTIVE,
    current_period_start/end set from `interval`) rather than
    IntegrationHandler's one-time-unlock semantics, because this is a
    renewing obligation, not a single purchase.
    """

    def apply_success(self, payment: PaymentHistory) -> None:
        from datetime import timedelta

        from apps.connectors.models import ConnectorAddonSubscription

        addon = payment.connector_addon_subscription
        now = timezone.now()
        # Grant what THIS payment bought. addon.interval follows the newest
        # click, so a monthly checkout paid after the buyer also opened an
        # annual one must not be given a year.
        for bought in ConnectorAddonSubscription.Interval.values:
            if payment.description.endswith(f"({bought})"):
                addon.interval = bought
                addon.amount = payment.expected_amount or payment.amount
        days = 365 if addon.interval == ConnectorAddonSubscription.Interval.ANNUAL else 30
        addon.status = ConnectorAddonSubscription.Status.ACTIVE
        addon.provider = "paystack"
        addon.current_period_start = now
        addon.current_period_end = now + timedelta(days=days)
        addon.save(update_fields=[
            "status", "provider", "interval", "amount",
            "current_period_start", "current_period_end", "updated_at",
        ])

    def apply_refund(self, payment: PaymentHistory, full: bool) -> None:
        from apps.connectors.models import ConnectorAddonSubscription

        addon = payment.connector_addon_subscription
        if full:
            addon.status = ConnectorAddonSubscription.Status.CANCELED
            addon.canceled_at = timezone.now()
            addon.save(update_fields=["status", "canceled_at", "updated_at"])
        else:
            logger.warning(
                "Partial refund on connector-addon payment ref=%s (addon=%s) — "
                "add-on left ACTIVE; no automatic action taken.",
                payment.provider_payment_id, addon.id,
            )


HANDLERS = {
    PaymentHistory.Kind.SUBSCRIPTION: SubscriptionHandler(),
    PaymentHistory.Kind.INTEGRATION: IntegrationHandler(),
    PaymentHistory.Kind.CONNECTOR_ADDON: ConnectorAddonHandler(),
}


def org_can_receive_integration_delivery(organisation) -> bool:
    """
    An OrganisationIntegrationEntitlement SURVIVES a lapsed/canceled
    Subscription by design — the org paid for it separately and does not
    lose it or need to re-purchase it merely because their plan lapsed.

    This function is what a *future* webhook-delivery Celery task calls to
    decide whether to actually SEND a webhook right now — it mirrors the
    exact reads-still-work/writes-blocked split that the `SubscriptionActive`
    permission already enforces everywhere else in the app (subscription
    lapsed => outbound/paid actions pause, but nothing already owned is
    deleted or lost), rather than inventing a new bespoke policy here.
    """
    try:
        sub = organisation.subscription
    except Exception:
        sub = None
    if sub is None:
        return False
    return sub.is_active


class PaymentEngine:

    @staticmethod
    def initiate(organisation, kind: str, target, user_email: str) -> dict:
        """
        target = Plan instance when kind == PaymentHistory.Kind.SUBSCRIPTION,
                 IntegrationProduct instance when kind == PaymentHistory.Kind.INTEGRATION,
                 (connector_key, interval) tuple when kind == PaymentHistory.Kind.CONNECTOR_ADDON
                 — there is no separate catalog model for the flat ₦4,500/mo
                 add-on price (see apps.connectors.pricing), so this takes
                 primitives instead of a persisted row like the other two kinds.
        """
        if kind == PaymentHistory.Kind.INTEGRATION:
            return PaymentEngine._initiate_integration(organisation, target, user_email)
        if kind == PaymentHistory.Kind.SUBSCRIPTION:
            return PaymentEngine._initiate_subscription(organisation, target, user_email)
        if kind == PaymentHistory.Kind.CONNECTOR_ADDON:
            connector_key, interval = target
            return PaymentEngine._initiate_connector_addon(organisation, connector_key, interval, user_email)
        raise ValueError(f"Unknown payment kind: {kind}")

    # ── Shared in-flight guard (one copy for all three kinds) ───────────────
    #
    # A PENDING row is created on every click, then only settled by a webhook
    # or a poll. If the customer closes the Paystack popup (or the tab, or the
    # initialize call dies after the row exists) that row used to stay PENDING
    # forever and every later click was refused. Rules for the newest PENDING
    # row on the same purchase target:
    #   * paid: grant it and say so; never start a second charge.
    #   * same item and price, checkout stored, under _REUSE_LIMIT, and not
    #     truly dead: hand back the SAME reference. Paystack accepts only one
    #     successful charge per reference, so this cannot charge twice and
    #     never blocks the user. Under _REUSE_WINDOW this skips the Paystack
    #     check altogether.
    #   * dead (failed, reversed, unknown reference), different item, no stored
    #     checkout, or over _REUSE_LIMIT: mark it FAILED and start fresh. The
    #     one exception is a different-item or data-less row that Paystack is
    #     still processing (or cannot be asked about), refused for up to
    #     _LIVE_MAX_AGE.

    @staticmethod
    def _check_pending(target: dict, description: str, expected_amount, user_email: str):
        """
        Call INSIDE the caller's transaction.atomic(), after the target row is
        locked. `target` filters PaymentHistory to this purchase. Returns None
        (nothing in flight), ("reuse", checkout_dict),
        ("stale", (payment, same_item)) or ("held", payment) for money taken
        and not yet resolved. May raise PaymentInProgress.
        """
        held = PaymentHistory.objects.filter(
            **target, status=PaymentHistory.Status.FAILED, description__startswith=_NEEDS_SUPPORT,
        ).order_by("-created_at").first()
        if held is not None and not PaymentHistory.objects.filter(
            **target, status=PaymentHistory.Status.SUCCEEDED, created_at__gt=held.created_at,
        ).exists():
            return ("held", held)

        payment = PaymentHistory.objects.select_for_update().filter(
            **target, status=PaymentHistory.Status.PENDING,
        ).order_by("-created_at").first()
        if payment is None:
            return None

        same_item = (
            payment.description == description
            and payment.expected_amount == expected_amount
        )
        if same_item and timezone.now() - payment.created_at < _REUSE_WINDOW:
            if payment.checkout_access_code or payment.checkout_url:
                return ("reuse", _checkout_data(payment, user_email))
            raise PaymentInProgress(
                "Your payment page is still being prepared. Please wait a few seconds and try again."
            )
        return ("stale", (payment, same_item))

    @staticmethod
    def _paystack_state(reference: str) -> str:
        """
        One of "success", "dead" (failed/never existed), "reversed" (money
        sent back), "abandoned" (checkout not completed, still open to pay),
        "live" (Paystack is processing it) or "unknown" (could not tell).
        Network call: callers must not hold a DB lock.

        "ongoing" counts as abandoned: Paystack reports it from the moment the
        form opens and keeps doing so long after the customer closes it.
        """
        try:
            resp = requests.get(
                f"{_PAYSTACK_API}/transaction/verify/{reference}",
                headers=_headers(),
                timeout=15,
            )
            if resp.status_code in (400, 404):
                # Paystack reports a reference it never saw as 400 or 404.
                body = resp.json()
                message = str(body.get("message", "")).lower()
                if body.get("code") == "transaction_not_found" or "reference not found" in message:
                    return "dead"
                logger.warning("Paystack verify returned %s for ref %s", resp.status_code, reference)
                return "unknown"
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            logger.warning("Paystack verify failed while resolving pending ref %s: %s", reference, e)
            return "unknown"

        if not data.get("status"):
            return "unknown"
        ps_status = (data.get("data") or {}).get("status")
        if ps_status in ("success", "abandoned", "reversed"):
            return ps_status
        if ps_status == "ongoing":
            return "abandoned"
        if ps_status == "failed":
            return "dead"
        if ps_status in ("pending", "processing", "queued"):
            return "live"
        return "unknown"

    @staticmethod
    def _fail_if_still_pending(payment_pk) -> str:
        """Mark FAILED only if still PENDING under lock, so a webhook that
        settled it a moment ago is never overwritten. Returns the status."""
        with transaction.atomic():
            payment = PaymentHistory.objects.select_for_update().get(pk=payment_pk)
            if payment.status == PaymentHistory.Status.PENDING:
                payment.status = PaymentHistory.Status.FAILED
                payment.save(update_fields=["status"])
            return payment.status

    @staticmethod
    def _settle_stale(payment: PaymentHistory, same_item: bool, user_email: str):
        """
        Resolve an older PENDING row. Returns a checkout dict to reopen, or
        None when the caller should look again (the row is no longer PENDING).
        Raises when no new charge may be started.
        """
        reference = payment.provider_payment_id
        state = PaymentEngine._paystack_state(reference)

        if state == "success":
            try:
                PaymentEngine.activate(reference)
            except PaymentNeedsSupport:
                raise
            except ValueError as e:
                logger.warning("Could not activate paid ref %s yet: %s", reference, e)

        # A webhook or poll may have settled the row while we were asking.
        payment.refresh_from_db()
        if payment.status == PaymentHistory.Status.SUCCEEDED:
            raise _already_completed()
        if state == "success":
            raise PaymentInProgress(
                "We could not confirm your earlier payment just now. Please try again in a moment."
            )
        if payment.status != PaymentHistory.Status.PENDING:
            return None

        age = timezone.now() - payment.created_at
        has_checkout = bool(payment.checkout_access_code or payment.checkout_url)
        if same_item and has_checkout and state not in ("dead", "reversed") and age < _REUSE_LIMIT:
            return _checkout_data(payment, user_email)

        if state in ("live", "unknown") and age < _LIVE_MAX_AGE:
            raise PaymentInProgress(
                "Your earlier payment is still being confirmed by Paystack. "
                "Please wait a few minutes before trying again."
            )

        if PaymentEngine._fail_if_still_pending(payment.pk) == PaymentHistory.Status.SUCCEEDED:
            raise _already_completed()
        return None

    @staticmethod
    def _run_guarded(reserve, user_email: str) -> dict:
        """
        `reserve()` runs one locked transaction and returns one of
        ("reuse", checkout_dict), ("stale", (payment, same_item)),
        ("held", payment) or ("new", (payment, payload, amount_kobo)).
        """
        for _ in range(_MAX_STALE_PASSES):
            outcome, value = reserve()
            if outcome == "reuse":
                return value
            if outcome == "new":
                payment, payload, amount_kobo = value
                return PaymentEngine._call_initialize(payment, payload, user_email, amount_kobo)
            if outcome == "held":
                # Outside the lock: a refund since then frees the purchase.
                if PaymentEngine._paystack_state(value.provider_payment_id) != "reversed":
                    raise _support_error(value.provider_payment_id)
                PaymentEngine._release_hold(value.pk)
                continue
            checkout = PaymentEngine._settle_stale(*value, user_email)
            if checkout is not None:
                return checkout
        raise PaymentInProgress(
            "A payment for this purchase is already in progress. Please wait a moment and try again."
        )

    @staticmethod
    def _initiate_connector_addon(organisation, connector_key: str, interval: str, user_email: str) -> dict:
        """
        Recurring ₦4,500/connector/month (or /year) add-on purchase — see
        apps.connectors.models.ConnectorAddonSubscription and
        ConnectorAddonHandler above. select_for_update + the shared in-flight
        guard stop a double-click/two-tab race minting two references.
        """
        from apps.connectors.models import Connector, ConnectorAddonSubscription
        from apps.connectors.pricing import price_for_interval

        if connector_key not in Connector.values:
            raise ValueError(f"Unknown connector: {connector_key!r}")
        if interval not in ConnectorAddonSubscription.Interval.values:
            raise ValueError(f"Unknown billing interval: {interval!r}")

        amount = price_for_interval(interval)
        amount_kobo = int(amount * 100)
        description = f"Pending payment for {connector_key} connector add-on ({interval})"

        def reserve():
            reference = f"ADDON-{uuid.uuid4().hex[:16].upper()}"
            with transaction.atomic():
                addon, created = ConnectorAddonSubscription.objects.get_or_create(
                    organisation=organisation,
                    connector_key=connector_key,
                    defaults={
                        "status": ConnectorAddonSubscription.Status.INCOMPLETE,
                        "interval": interval,
                        "amount": amount,
                    },
                )
                if not created:
                    addon = ConnectorAddonSubscription.objects.select_for_update().get(pk=addon.pk)
                    if addon.is_active:
                        raise ValueError(f"This organisation already has an active {connector_key} add-on.")

                    pending = PaymentEngine._check_pending(
                        {"connector_addon_subscription": addon},
                        description, amount, user_email,
                    )
                    if pending is not None:
                        return pending

                    # Renewing/upgrading an existing (lapsed/canceled) row rather
                    # than creating a second one (unique_together would reject
                    # it anyway, and re-using it preserves history).
                    addon.interval = interval
                    addon.amount = amount
                    addon.save(update_fields=["interval", "amount", "updated_at"])

                payment = PaymentHistory.objects.create(
                    kind=PaymentHistory.Kind.CONNECTOR_ADDON,
                    organisation=organisation,
                    connector_addon_subscription=addon,
                    expected_amount=amount,
                    amount=amount,
                    status=PaymentHistory.Status.PENDING,
                    provider_payment_id=reference,
                    description=description,
                )

            payload = {
                "email": user_email,
                "amount": amount_kobo,
                "reference": reference,
                "currency": "NGN",
                "metadata": {
                    "payment_kind": "connector_addon",
                    "connector_key": connector_key,
                    "interval": interval,
                    "org_id": str(organisation.id),
                },
            }
            return ("new", (payment, payload, amount_kobo))

        return PaymentEngine._run_guarded(reserve, user_email)

    @staticmethod
    def _initiate_subscription(organisation, plan: Plan, user_email: str) -> dict:
        description = f"Pending payment for {plan.name} plan"

        def reserve():
            reference = f"SUB-{uuid.uuid4().hex[:16].upper()}"
            # Resolve (but do not activate) the org's Subscription row up front.
            # Required by the DB CHECK constraint
            # `payment_history_exactly_one_target_when_settled`: a
            # kind=subscription row needs a non-null `subscription` FK the
            # moment it is anything other than PENDING (e.g. FAILED), so the
            # FK cannot wait until apply_success.
            with transaction.atomic():
                sub = _get_sub(organisation)
                if sub is None:
                    sub = Subscription.objects.create(plan=plan, status=Subscription.Status.INCOMPLETE)
                    organisation.subscription = sub
                    organisation.save(update_fields=["subscription"])
                else:
                    # Lock the subscription row so two concurrent clicks
                    # serialise on the in-flight check below.
                    sub = Subscription.objects.select_for_update().get(pk=sub.pk)

                # Charge less any commission credit already spent on this
                # subscription. Decided here, never taken from the client.
                payable = plan.price
                credit = _unused_credit(sub)
                if credit > 0:
                    if credit >= plan.price:
                        raise ValueError(
                            "Your applied credit is more than this plan costs. "
                            "Please choose your current plan or contact support."
                        )
                    payable = plan.price - credit
                amount_kobo = int(payable * 100)

                pending = PaymentEngine._check_pending(
                    {"kind": PaymentHistory.Kind.SUBSCRIPTION, "subscription": sub},
                    description, payable, user_email,
                )
                if pending is not None:
                    return pending

                payment = PaymentHistory.objects.create(
                    kind=PaymentHistory.Kind.SUBSCRIPTION,
                    organisation=organisation,
                    subscription=sub,
                    expected_amount=payable,
                    amount=payable,
                    status=PaymentHistory.Status.PENDING,
                    provider_payment_id=reference,
                    description=description,
                )

            payload = {
                "email": user_email,
                "amount": amount_kobo,
                "reference": reference,
                "currency": "NGN",
                "metadata": {
                    "payment_kind": "subscription",
                    "plan_id": str(plan.id),
                    "plan_slug": plan.slug,
                    "org_id": str(organisation.id),
                },
            }
            return ("new", (payment, payload, amount_kobo))

        return PaymentEngine._run_guarded(reserve, user_email)

    @staticmethod
    def _initiate_integration(organisation, product: IntegrationProduct, user_email: str) -> dict:
        # Entitlement lookup, ACTIVE check, in-flight check and the new PENDING
        # row all happen in ONE locked transaction: select_for_update() on the
        # entitlement makes a second near-simultaneous request (double-click,
        # two tabs) wait for the first to commit its PENDING row and then see
        # it, so two references (and two real charges) cannot be minted for one
        # entitlement.
        amount_kobo = int(product.price * 100)
        description = f"Pending payment for {product.name} integration"

        def reserve():
            reference = f"INT-{uuid.uuid4().hex[:16].upper()}"
            with transaction.atomic():
                entitlement, created = OrganisationIntegrationEntitlement.objects.get_or_create(
                    organisation=organisation,
                    product=product,
                    defaults={"status": OrganisationIntegrationEntitlement.Status.PENDING},
                )
                if not created:
                    entitlement = OrganisationIntegrationEntitlement.objects.select_for_update().get(
                        pk=entitlement.pk,
                    )
                    if entitlement.status == OrganisationIntegrationEntitlement.Status.ACTIVE:
                        raise ValueError("This organisation already owns this integration.")

                    pending = PaymentEngine._check_pending(
                        {"integration_entitlement": entitlement},
                        description, product.price, user_email,
                    )
                    if pending is not None:
                        return pending

                payment = PaymentHistory.objects.create(
                    kind=PaymentHistory.Kind.INTEGRATION,
                    organisation=organisation,
                    integration_entitlement=entitlement,
                    expected_amount=product.price,
                    amount=product.price,
                    status=PaymentHistory.Status.PENDING,
                    provider_payment_id=reference,
                    description=description,
                )

            payload = {
                "email": user_email,
                "amount": amount_kobo,
                "reference": reference,
                "currency": "NGN",
                "metadata": {
                    "payment_kind": "integration",
                    "product_key": product.key,
                    "org_id": str(organisation.id),
                },
            }
            return ("new", (payment, payload, amount_kobo))

        return PaymentEngine._run_guarded(reserve, user_email)

    @staticmethod
    def _call_initialize(payment: PaymentHistory, payload: dict, user_email: str, amount_kobo: int) -> dict:
        try:
            resp = requests.post(
                f"{_PAYSTACK_API}/transaction/initialize",
                json=payload,
                headers=_headers(),
                timeout=(5, 15),  # 5s to connect, 15s to answer
            )
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            payment.status = PaymentHistory.Status.FAILED
            payment.save(update_fields=["status"])
            logger.error("Paystack initialize transaction failed for ref %s: %s", payment.provider_payment_id, e)
            raise ValueError("Could not connect to Paystack. Please try again.") from e

        if not data.get("status"):
            payment.status = PaymentHistory.Status.FAILED
            payment.save(update_fields=["status"])
            msg = data.get("message", "Unknown Paystack error")
            logger.error("Paystack initialize failed: %s", msg)
            raise ValueError(f"Paystack error: {msg}")

        authorization_url = data["data"]["authorization_url"]
        access_code = data["data"].get("access_code", "")
        # Persist the checkout so a second click can be handed the same one.
        payment.checkout_url = authorization_url[:500]
        payment.checkout_access_code = access_code[:100]
        payment.save(update_fields=["checkout_url", "checkout_access_code"])

        public_key = getattr(settings, "PAYSTACK_PUBLIC_KEY", "")
        return {
            "authorization_url": authorization_url,
            "reference": payment.provider_payment_id,
            "access_code": access_code,
            "public_key": public_key,
            "amount_kobo": amount_kobo,
            "email": user_email,
        }

    @staticmethod
    def _mark_failed(payment: PaymentHistory) -> None:
        """
        Persist a FAILED status in its OWN committed transaction, independent
        of the caller's atomic block. `activate` raises ValueError right after
        calling this on every rejection path — if the FAILED write lived
        inside the same atomic block as the raise, Django would roll the
        whole transaction back (including the FAILED write itself), silently
        leaving the row stuck on PENDING forever with no record of the
        rejection reason ever having been persisted.
        """
        with transaction.atomic():
            payment.status = PaymentHistory.Status.FAILED
            payment.save(update_fields=["status"])

    @staticmethod
    def _warn_if_superseded(payment: PaymentHistory) -> None:
        """A payment we had given up on was paid after all. If a newer attempt
        exists for the same purchase, ops must check for a double charge."""
        target = {
            "subscription_id": payment.subscription_id,
            "integration_entitlement_id": payment.integration_entitlement_id,
            "connector_addon_subscription_id": payment.connector_addon_subscription_id,
        }
        newer = PaymentHistory.objects.filter(
            **target, kind=payment.kind, created_at__gt=payment.created_at,
            status__in=[PaymentHistory.Status.PENDING, PaymentHistory.Status.SUCCEEDED],
        ).values_list("provider_payment_id", flat=True)[:3]
        if newer:
            logger.error(
                "POSSIBLE DOUBLE CHARGE: late success on ref=%s org=%s, newer attempts %s",
                payment.provider_payment_id, payment.organisation_id, list(newer),
            )

    @staticmethod
    def _release_hold(payment_pk) -> None:
        """The money went back to the customer: stop refusing new charges."""
        with transaction.atomic():
            row = PaymentHistory.objects.select_for_update().get(pk=payment_pk)
            if row.status == PaymentHistory.Status.FAILED:
                row.description = row.description.removeprefix(_NEEDS_SUPPORT)
                row.save(update_fields=["description"])

    @staticmethod
    def _reject_paid(payment: PaymentHistory, reason: str) -> None:
        """Paystack took the money but we cannot grant it: record that on the
        row (so no second charge is offered), alert, and tell the user."""
        with transaction.atomic():
            row = PaymentHistory.objects.select_for_update().get(pk=payment.pk)
            if row.status != PaymentHistory.Status.SUCCEEDED:
                row.status = PaymentHistory.Status.FAILED
                if not row.description.startswith(_NEEDS_SUPPORT):
                    row.description = f"{_NEEDS_SUPPORT}{row.description}"[:255]
                row.save(update_fields=["status", "description"])
        logger.error(
            "PAID BUT NOT ACTIVATED ref=%s kind=%s org=%s: %s",
            payment.provider_payment_id, payment.kind, payment.organisation_id, reason,
        )
        raise _support_error(payment.provider_payment_id)

    @staticmethod
    def activate(reference: str) -> PaymentHistory:
        """
        Idempotent, race-safe settlement of a payment reference. Callable from
        the webhook route, the browser-return verify-payment poll, and the
        check-payment silent poll — always the same code path.
        """
        with transaction.atomic():
            try:
                payment = PaymentHistory.objects.select_for_update().get(provider_payment_id=reference)
            except PaymentHistory.DoesNotExist:
                raise ValueError("Payment reference not found.")

            if payment.status == PaymentHistory.Status.SUCCEEDED:
                return payment  # idempotent no-op — duplicate webhook/poll delivery

        # Paystack HTTP call deliberately made OUTSIDE the row lock / atomic
        # block above — an external network call must never hold a DB
        # transaction (and therefore the row lock) open for its duration.
        try:
            resp = requests.get(
                f"{_PAYSTACK_API}/transaction/verify/{reference}",
                headers=_headers(),
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as e:
            logger.error("Paystack verify transaction failed for ref %s: %s", reference, e)
            raise ValueError("Could not verify payment with Paystack. Please try again.") from e

        ps_status = data.get("data", {}).get("status") if data.get("status") else None
        if ps_status != "success":
            # Only a genuinely TERMINAL Paystack status may poison this row.
            # This function is now polled repeatedly (background poll right
            # after checkout opens, a silent check on every page load, plus
            # the manual "Restore access" button) — the very first tick
            # typically fires while the customer hasn't finished paying yet,
            # long before a real "success". Marking FAILED on that first
            # transient "abandoned"/"pending"/"processing" read permanently
            # bricks a payment that goes on to genuinely succeed minutes
            # later, since every subsequent check then finds no PENDING row
            # left to re-verify. A confirmed production incident: a real
            # ₦15k bank-transfer payment succeeded 6 minutes after checkout
            # opened, well past the first poll tick, and was wrongly marked
            # FAILED by this exact line before this fix.
            if ps_status in ("failed", "reversed"):
                PaymentEngine._mark_failed(payment)
                if ps_status == "reversed":
                    PaymentEngine._release_hold(payment.pk)
            raise ValueError("Payment was not successful. Please try again or contact support.")

        tx = data["data"]

        expected_kobo = int((payment.expected_amount or payment.amount) * 100)
        actual_kobo = int(tx.get("amount") or 0)
        # >= not != : Paystack can add its own convenience fee on top of the
        # amount we initialized with (seen on the bank_transfer channel) and
        # passes that fee's cost to the customer, so a genuine successful
        # payment can legitimately come back slightly ABOVE what we expected.
        # Only genuine underpayment is a real mismatch worth rejecting.
        if actual_kobo < expected_kobo:
            PaymentEngine._reject_paid(payment, (
                f"Amount mismatch: expected at least {expected_kobo} kobo, got {actual_kobo} kobo."
            ))

        metadata = tx.get("metadata") or {}
        tx_org_id = metadata.get("org_id")
        if tx_org_id != str(payment.organisation_id):
            PaymentEngine._reject_paid(payment, (
                f"Organisation mismatch: payment belongs to org {payment.organisation_id}, "
                f"transaction metadata claims org {tx_org_id}."
            ))

        if payment.kind == PaymentHistory.Kind.SUBSCRIPTION:
            plan_id = metadata.get("plan_id")
            try:
                plan = Plan.objects.get(id=plan_id, is_active=True)
            except Plan.DoesNotExist:
                PaymentEngine._reject_paid(payment, "Plan not found for this payment reference.")
            payment._resolved_plan = plan  # stashed for SubscriptionHandler.apply_success

        with transaction.atomic():
            # Re-lock: another activate() call could have raced us between the
            # first lock release (above) and here. Re-check SUCCEEDED under
            # lock before committing the grant, so two concurrent callers who
            # both passed verification can't both apply_success.
            payment = PaymentHistory.objects.select_for_update().get(pk=payment.pk)
            if payment.status == PaymentHistory.Status.SUCCEEDED:
                return payment
            if payment.kind == PaymentHistory.Kind.SUBSCRIPTION:
                payment._resolved_plan = plan

            if payment.status == PaymentHistory.Status.FAILED:
                PaymentEngine._warn_if_superseded(payment)
            payment.amount = Decimal(actual_kobo) / Decimal("100")
            payment.status = PaymentHistory.Status.SUCCEEDED
            payment.description = payment.description.removeprefix(_NEEDS_SUPPORT)
            payment.save(update_fields=["amount", "status", "description"])

            HANDLERS[payment.kind].apply_success(payment)
        return payment

    @staticmethod
    @transaction.atomic
    def handle_refund_webhook(refund_data: dict) -> None:
        """
        refund_data is the Paystack refund event's `data` object
        (refund.processed / refund.failed / refund.pending).

        Shape assumption (see module report for the WebFetch/WebSearch
        verification attempt and outcome — Paystack's own docs returned 403
        to automated fetches; no source produced a fully authoritative literal
        JSON example): the primary path is a nested transaction object,
        refund_data['transaction']['reference'], matching Paystack's
        documented Refund object which embeds the full Transaction object
        under the `transaction` key. A flat `transaction_reference` field was
        also referenced by a third-party integration guide as an alternative
        shape actually seen in production payloads, so it's tried as a
        fallback. The refunded amount is refund_data['amount'] in kobo either
        way. If neither shape matches, we log and return without raising —
        never crash the webhook endpoint or cause Paystack to retry-storm on
        a payload shape we didn't anticipate; this must be confirmed against
        a real Paystack refund webhook delivery before this path is trusted
        in production, e.g. via the dashboard's webhook log/replay tool.
        """
        transaction_obj = refund_data.get("transaction") or {}
        reference = transaction_obj.get("reference") or refund_data.get("transaction_reference")
        if not reference:
            logger.error("Refund webhook missing transaction reference: %s", refund_data)
            return

        try:
            payment = PaymentHistory.objects.select_for_update().get(provider_payment_id=reference)
        except PaymentHistory.DoesNotExist:
            logger.error("Refund webhook: no PaymentHistory found for ref %s", reference)
            return

        try:
            refunded_amount = Decimal(str(refund_data.get("amount", 0))) / Decimal("100")
        except Exception:
            logger.error("Refund webhook: could not parse amount for ref %s: %s", reference, refund_data)
            return

        full = refunded_amount >= payment.amount
        payment.status = (
            PaymentHistory.Status.REFUNDED if full else PaymentHistory.Status.PARTIALLY_REFUNDED
        )
        payment.save(update_fields=["status"])

        HANDLERS[payment.kind].apply_refund(payment, full=full)
        logger.info(
            "Refund processed for ref=%s kind=%s full=%s amount=%s",
            reference, payment.kind, full, refunded_amount,
        )
