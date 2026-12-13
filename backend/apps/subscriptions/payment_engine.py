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
_MAX_STALE_PASSES = 5


class PaymentInProgress(ValueError):
    """An earlier payment for the same purchase is still in flight."""
    code = "payment_in_progress"


class PaymentAlreadyCompleted(ValueError):
    """The earlier payment actually succeeded; nothing more to charge."""
    code = "payment_already_completed"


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
        days = 365 if addon.interval == ConnectorAddonSubscription.Interval.ANNUAL else 30
        addon.status = ConnectorAddonSubscription.Status.ACTIVE
        addon.provider = "paystack"
        addon.current_period_start = now
        addon.current_period_end = now + timedelta(days=days)
        addon.save(update_fields=[
            "status", "provider", "current_period_start", "current_period_end", "updated_at",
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
    # forever and every later click was refused. Now, for the newest PENDING
    # row on the same purchase target:
    #   * younger than _REUSE_WINDOW and for the same item: hand back the SAME
    #     checkout (same reference), so a real double-click cannot mint a
    #     second charge; if the first click has not finished talking to
    #     Paystack yet, ask the user to wait a few seconds.
    #   * otherwise: ask Paystack (outside any DB lock). Paid -> grant it and
    #     tell the user. Abandoned/failed/unknown reference -> mark the old row
    #     FAILED and carry on with a fresh attempt. Still being processed, or
    #     Paystack could not be reached -> refuse safely (never risk a second
    #     charge for a payment that may yet land).

    @staticmethod
    def _check_pending(pending_qs, description: str, expected_amount, user_email: str):
        """
        Call INSIDE the caller's transaction.atomic(), after the target row is
        locked. Returns None (nothing in flight), ("reuse", checkout_dict) or
        ("stale", payment). May raise PaymentInProgress.
        """
        payment = pending_qs.select_for_update().order_by("-created_at").first()
        if payment is None:
            return None

        same_item = (
            payment.description == description
            and payment.expected_amount == expected_amount
        )
        if same_item and timezone.now() - payment.created_at < _REUSE_WINDOW:
            if payment.checkout_access_code or payment.checkout_url:
                return ("reuse", {
                    "authorization_url": payment.checkout_url,
                    "reference": payment.provider_payment_id,
                    "access_code": payment.checkout_access_code,
                    "public_key": getattr(settings, "PAYSTACK_PUBLIC_KEY", ""),
                    "amount_kobo": int(expected_amount * 100),
                    "email": user_email,
                })
            raise PaymentInProgress(
                "Your payment page is still being prepared. Please wait a few seconds and try again."
            )
        return ("stale", payment)

    @staticmethod
    def _paystack_state(reference: str) -> str:
        """
        One of "success", "dead" (abandoned/failed/reversed/never existed),
        "live" (Paystack still processing it) or "unknown" (could not tell).
        Network call: callers must not hold a DB lock.
        """
        try:
            resp = requests.get(
                f"{_PAYSTACK_API}/transaction/verify/{reference}",
                headers=_headers(),
                timeout=15,
            )
            if resp.status_code == 404:
                return "dead"
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            logger.warning("Paystack verify failed while resolving pending ref %s: %s", reference, e)
            return "unknown"

        if not data.get("status"):
            return "dead"
        ps_status = (data.get("data") or {}).get("status")
        if ps_status == "success":
            return "success"
        if ps_status in ("abandoned", "failed", "reversed"):
            return "dead"
        if ps_status in ("ongoing", "pending", "processing", "queued"):
            return "live"
        return "unknown"

    @staticmethod
    def _fail_if_still_pending(payment_pk) -> None:
        """Mark FAILED only if still PENDING under lock, so a webhook that
        settled it a moment ago is never overwritten."""
        with transaction.atomic():
            payment = PaymentHistory.objects.select_for_update().filter(
                pk=payment_pk, status=PaymentHistory.Status.PENDING,
            ).first()
            if payment is not None:
                payment.status = PaymentHistory.Status.FAILED
                payment.save(update_fields=["status"])

    @staticmethod
    def _settle_stale(payment: PaymentHistory) -> None:
        """
        Resolve an old PENDING row. Returns normally when the row is now FAILED
        (caller may start a fresh attempt); raises PaymentAlreadyCompleted or
        PaymentInProgress otherwise.
        """
        reference = payment.provider_payment_id
        state = PaymentEngine._paystack_state(reference)

        if state == "success":
            try:
                PaymentEngine.activate(reference)
            except ValueError:
                payment.refresh_from_db()
                if payment.status == PaymentHistory.Status.FAILED:
                    return  # activate rejected it (e.g. underpaid) and already failed it
                if payment.status != PaymentHistory.Status.SUCCEEDED:
                    raise PaymentInProgress(
                        "We could not confirm your earlier payment just now. Please try again in a moment."
                    )
            raise PaymentAlreadyCompleted(
                "Your payment already went through, so you have not been charged again. "
                "Your purchase is now active."
            )

        if state == "unknown":
            raise PaymentInProgress(
                "We could not check your earlier payment just now. Please try again in a moment."
            )

        if state == "live" and timezone.now() - payment.created_at < _LIVE_MAX_AGE:
            raise PaymentInProgress(
                "Your earlier payment is still being confirmed by Paystack. "
                "Please wait a few minutes before trying again."
            )

        PaymentEngine._fail_if_still_pending(payment.pk)

    @staticmethod
    def _run_guarded(reserve, user_email: str) -> dict:
        """
        `reserve()` runs one locked transaction and returns one of
        ("reuse", checkout_dict), ("stale", payment) or
        ("new", (payment, payload, amount_kobo)).
        """
        for _ in range(_MAX_STALE_PASSES):
            outcome, value = reserve()
            if outcome == "reuse":
                return value
            if outcome == "new":
                payment, payload, amount_kobo = value
                return PaymentEngine._call_initialize(payment, payload, user_email, amount_kobo)
            PaymentEngine._settle_stale(value)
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
                        PaymentHistory.objects.filter(
                            connector_addon_subscription=addon,
                            status=PaymentHistory.Status.PENDING,
                        ),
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
        amount_kobo = int(plan.price * 100)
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

                pending = PaymentEngine._check_pending(
                    PaymentHistory.objects.filter(
                        kind=PaymentHistory.Kind.SUBSCRIPTION,
                        subscription=sub,
                        status=PaymentHistory.Status.PENDING,
                    ),
                    description, plan.price, user_email,
                )
                if pending is not None:
                    return pending

                payment = PaymentHistory.objects.create(
                    kind=PaymentHistory.Kind.SUBSCRIPTION,
                    organisation=organisation,
                    subscription=sub,
                    expected_amount=plan.price,
                    amount=plan.price,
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
                        PaymentHistory.objects.filter(
                            integration_entitlement=entitlement,
                            status=PaymentHistory.Status.PENDING,
                        ),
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
        except requests.RequestException as e:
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
            PaymentEngine._mark_failed(payment)
            raise ValueError(
                f"Amount mismatch for payment {reference}: expected at least {expected_kobo} kobo, "
                f"got {actual_kobo} kobo."
            )

        metadata = tx.get("metadata") or {}
        tx_org_id = metadata.get("org_id")
        if tx_org_id != str(payment.organisation_id):
            PaymentEngine._mark_failed(payment)
            raise ValueError(
                f"Organisation mismatch for payment {reference}: payment belongs to "
                f"org {payment.organisation_id}, transaction metadata claims org {tx_org_id}."
            )

        if payment.kind == PaymentHistory.Kind.SUBSCRIPTION:
            plan_id = metadata.get("plan_id")
            try:
                plan = Plan.objects.get(id=plan_id, is_active=True)
            except Plan.DoesNotExist:
                PaymentEngine._mark_failed(payment)
                raise ValueError("Plan not found for this payment reference.")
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

            payment.amount = Decimal(actual_kobo) / Decimal("100")
            payment.status = PaymentHistory.Status.SUCCEEDED
            payment.save(update_fields=["amount", "status"])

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
