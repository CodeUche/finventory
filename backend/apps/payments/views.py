"""
Payment endpoints.

Webhook security, in order:
  1. IP throttling — a flood must not become a database write.
  2. Organisation resolution from the payload, so an event is only ever verified
     against the key of the org it claims to belong to.
  3. Provider signature verification with the merchant's own secret.
  4. Replay protection in PaymentService.settle.

We answer 200 to anything we deliberately drop. Providers retry aggressively on
non-2xx, and a retry storm against a spoofed event helps nobody.
"""

import hashlib
import hmac
import json
import logging
import time

from django.conf import settings
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from apps.core.mixins import TenantFilterMixin
from apps.core.permissions import IsOwnerOrAdmin, IsStaff
from apps.core.tenant_context import bound_to, tenant_ids_for, tenant_of
from apps.core.throttles import WebhookRateThrottle
from apps.sales.models import Invoice

from .models import (
    BankTransferClaim, MerchantBankAccount, PaymentGatewayConfig, PaymentLink,
    VirtualAccount,
)
from .providers import PaymentProviderError, get_provider
from .serializers import (
    BankTransferClaimSerializer, MerchantBankAccountSerializer,
    PaymentGatewayConfigSerializer, PaymentLinkSerializer, VirtualAccountSerializer,
)
from .services import PaymentService

logger = logging.getLogger(__name__)

# How long one unsigned webhook may spend looking for the merchant that signed it.
WEBHOOK_SEARCH_SECONDS = 10


def _fail(exc, code=422):
    return Response({'error': str(exc)}, status=code)


class PaymentGatewayConfigViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """A merchant's own gateway keys. Secrets are never echoed back."""

    serializer_class = PaymentGatewayConfigSerializer
    permission_classes = [IsAuthenticated, IsOwnerOrAdmin]

    def get_queryset(self):
        return PaymentGatewayConfig.objects.filter(organisation=self._get_organisation())


class MerchantBankAccountViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """Bank accounts the merchant wants customers to transfer into."""

    serializer_class = MerchantBankAccountSerializer
    permission_classes = [IsAuthenticated, IsOwnerOrAdmin]

    def get_queryset(self):
        return MerchantBankAccount.objects.filter(organisation=self._get_organisation())


class PaymentLinkViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    serializer_class = PaymentLinkSerializer
    permission_classes = [IsAuthenticated, IsStaff]
    http_method_names = ['get', 'post', 'head', 'options']

    def get_queryset(self):
        return PaymentLink.objects.filter(
            organisation=self._get_organisation()
        ).select_related('invoice')

    @action(detail=False, methods=['post'])
    def create_link(self, request):
        org = self._get_organisation()
        invoice = Invoice.objects.filter(
            id=request.data.get('invoice_id'), organisation=org,
        ).first()
        if invoice is None:
            return Response({'error': 'Invoice not found'}, status=404)
        try:
            link = PaymentService.create_payment_link(
                invoice, callback_url=request.data.get('callback_url', ''),
            )
        except PaymentProviderError as exc:
            return _fail(exc)
        return Response(PaymentLinkSerializer(link).data, status=status.HTTP_201_CREATED)


class VirtualAccountViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """One-time account numbers issued per sale."""

    serializer_class = VirtualAccountSerializer
    permission_classes = [IsAuthenticated, IsStaff]
    http_method_names = ['get', 'post', 'head', 'options']

    def get_queryset(self):
        return VirtualAccount.objects.filter(
            organisation=self._get_organisation()
        ).select_related('invoice')

    @action(detail=False, methods=['post'])
    def issue(self, request):
        org = self._get_organisation()
        invoice = Invoice.objects.filter(
            id=request.data.get('invoice_id'), organisation=org,
        ).first()
        if invoice is None:
            return Response({'error': 'Invoice not found'}, status=404)
        try:
            account = PaymentService.create_virtual_account(invoice)
        except PaymentProviderError as exc:
            return _fail(exc)
        return Response(VirtualAccountSerializer(account).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def status(self, request, pk=None):
        """Polled by the checkout screen while the payer transfers."""
        account = self.get_object()
        return Response({
            'status': 'expired' if account.is_expired else account.status,
            'paid_at': account.paid_at,
            'invoice_status': account.invoice.status,
            'amount_due': account.invoice.amount_due,
        })


class BankTransferClaimViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """Transfers into the merchant's own account, pending human confirmation."""

    serializer_class = BankTransferClaimSerializer
    permission_classes = [IsAuthenticated, IsStaff]

    def get_queryset(self):
        return BankTransferClaim.objects.filter(
            organisation=self._get_organisation()
        ).select_related('invoice', 'bank_account')

    @action(detail=True, methods=['post'])
    def confirm(self, request, pk=None):
        try:
            claim = PaymentService.confirm_bank_transfer(
                self.get_object(), request.user, request.data.get('note', ''),
            )
        except PaymentProviderError as exc:
            return _fail(exc)
        return Response(BankTransferClaimSerializer(claim).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        try:
            claim = PaymentService.reject_bank_transfer(
                self.get_object(), request.user, request.data.get('note', ''),
            )
        except PaymentProviderError as exc:
            return _fail(exc)
        return Response(BankTransferClaimSerializer(claim).data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def payment_options(request):
    """What this merchant can currently collect with."""
    org = getattr(request, 'organisation', None)
    if org is None:
        from apps.tenancy.middleware import resolve_organisation
        org = resolve_organisation(request)
    options = PaymentService.payment_options(org)
    options['bank_accounts'] = MerchantBankAccountSerializer(
        options['bank_accounts'], many=True,
    ).data
    return Response(options)


# ── Webhooks ────────────────────────────────────────────────────────────────
def _org_id_from_payload(provider_slug, payload):
    """Pull the organisation out of whatever shape this provider sends."""
    if provider_slug == 'paystack':
        return ((payload.get('data') or {}).get('metadata') or {}).get('org_id')
    if provider_slug == 'monnify':
        data = payload.get('eventData') or {}
        meta = data.get('metaData') or data.get('metadata') or {}
        return meta.get('org_id')
    return None


def _verify_platform_signature(raw_body: bytes, headers) -> bool:
    """
    Verify a webhook against Audity's OWN Paystack secret (platform-level
    billing — subscriptions and integration purchases), as opposed to a
    merchant's own PaymentGatewayConfig secret (their customer sales).

    There is deliberately no PaymentGatewayConfig row for Audity's own
    account (that table is for merchants' keys), so platform-signed events
    could never verify via the per-merchant loop below — that was the bug:
    activate_from_webhook was unreachable from the real webhook route.
    """
    secret = getattr(settings, "PAYSTACK_SECRET_KEY", "")
    received = (headers.get("HTTP_X_PAYSTACK_SIGNATURE") or "").strip()
    if not secret or not received:
        return False
    expected = hmac.new(secret.encode(), msg=raw_body, digestmod=hashlib.sha512).hexdigest()
    try:
        return hmac.compare_digest(expected, received)
    except (TypeError, ValueError):
        return False


def _act_on_verified_event(provider, provider_slug, config, payload):
    """The signature matched ``config``; act for that merchant and no other."""
    event = provider.parse_event(payload)
    if event is None:
        return Response({'status': 'ignored'})

    # Audity's own subscription billing is handled only on the platform-signed route above.
    # A merchant-signed event must never reach plan activation, whatever its metadata says.
    outcome = PaymentService.settle(config.organisation, provider_slug, event)
    logger.info("%s webhook %s → %s", provider_slug, event.event_id, outcome)
    return Response({'status': outcome})


def _handle_webhook(request, provider_slug, url_org_id=None):
    raw_body = request.body
    try:
        payload = json.loads(raw_body or b'{}')
    except ValueError:
        return Response({'status': 'ignored'})

    # Platform trust-domain check FIRST — cheap (one HMAC compute) and, when
    # it verifies, completely bypasses the per-merchant-config loop below
    # since a platform-billing event has nothing to do with any merchant.
    if provider_slug == 'paystack' and _verify_platform_signature(raw_body, request.META):
        try:
            from apps.subscriptions.payment_engine import PaymentEngine

            event = payload.get('event') or ''
            data = payload.get('data') or {}

            # PaymentHistory is tenant-locked and this call has no tenant: bind
            # to the owner of the reference. Done here, on the signed route, and
            # NOT inside PaymentEngine, which signed-in users also reach with a
            # reference they typed.
            if event.startswith('refund.'):
                refunded = (data.get('transaction') or {}).get('reference') \
                    or data.get('transaction_reference')
                with tenant_of('payment_reference', refunded):
                    PaymentEngine.handle_refund_webhook(data)
                return Response({'status': 'refund_processed'})

            payment_kind = (data.get('metadata') or {}).get('payment_kind')
            if payment_kind in ('subscription', 'integration', 'connector_addon'):
                reference = data.get('reference', '')
                with tenant_of('payment_reference', reference):
                    PaymentEngine.activate(reference)
                return Response({'status': payment_kind})

            logger.info("Platform paystack webhook event=%s ignored (no matching handler)", event)
            return Response({'status': 'ignored'})
        except Exception:
            logger.exception("Platform webhook handling failed for provider=%s", provider_slug)
            return Response({'status': 'error_logged'})

    # A provider calls with no tenant. Get the ids (only ids) of merchants who
    # use this provider, then bind to one at a time and read its settings under
    # row-level security. The secrets never leave that tenant's context.
    candidates = tenant_ids_for('gateway_provider', provider_slug)
    # The merchant's own webhook address names the business; otherwise the payload
    # may. Either only narrows who is tried: the signature must still match that
    # merchant's own secret.
    org_id = url_org_id or _org_id_from_payload(provider_slug, payload)
    if org_id:
        candidates = [c for c in candidates if c == str(org_id).lower()]

    # Without an org hint we must try each merchant's secret — only the one that
    # actually signed this event can verify it, so nothing is trusted blindly.
    # Every candidate is tried (there used to be a cap of 50, which silently
    # dropped a genuine payment from any merchant past the 50th). Each try is one
    # indexed read and one HMAC, and the route is rate-limited.
    deadline = time.monotonic() + WEBHOOK_SEARCH_SECONDS
    verified = []
    for candidate in candidates:
        if time.monotonic() > deadline:
            # Bounded work per unsigned request. 503 makes the provider retry.
            logger.warning("%s webhook: search for the signing merchant ran out of time", provider_slug)
            return Response({'status': 'busy'}, status=503)
        with bound_to(candidate):
            config = (
                PaymentGatewayConfig.objects
                .filter(organisation_id=candidate, provider=provider_slug, is_active=True)
                .select_related('organisation').first()
            )
            if config is None:
                continue
            provider = get_provider(config)
            if not provider.verify_signature(raw_body, request.META):
                continue
            if org_id:
                # the address names the business: no guessing involved
                return _act_on_verified_event(provider, provider_slug, config, payload)
            verified.append(candidate)

    if len(verified) > 1:
        # The same secret is on more than one business: we cannot tell whose payment this is.
        # 503 makes the provider retry; nothing is settled for anyone.
        logger.error("%s webhook verified against %d merchants (shared secret); refusing to guess",
                     provider_slug, len(verified))
        return Response({'status': 'ambiguous'}, status=503)
    if verified:
        with bound_to(verified[0]):
            config = (
                PaymentGatewayConfig.objects
                .filter(organisation_id=verified[0], provider=provider_slug, is_active=True)
                .select_related('organisation').first()
            )
            if config is not None:
                return _act_on_verified_event(get_provider(config), provider_slug, config, payload)

    logger.warning(
        "%s webhook could not be verified against any active configuration (ip=%s)",
        provider_slug, request.META.get('REMOTE_ADDR', 'unknown'),
    )
    return Response({'status': 'unverified'}, status=400)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([WebhookRateThrottle])
def paystack_webhook(request, org_id=None):
    """POST /api/v1/payments/webhook/paystack/[<business id>/]"""
    return _handle_webhook(request, 'paystack', org_id)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([WebhookRateThrottle])
def monnify_webhook(request, org_id=None):
    """POST /api/v1/payments/webhook/monnify/[<business id>/]"""
    return _handle_webhook(request, 'monnify', org_id)
