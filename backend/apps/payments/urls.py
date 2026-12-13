from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .gateway_settlement_views import GatewaySettlementViewSet
from .settlement_views import SettlementBatchViewSet, SettlementLineViewSet
from .views import (
    BankTransferClaimViewSet, MerchantBankAccountViewSet, PaymentGatewayConfigViewSet,
    PaymentLinkViewSet, VirtualAccountViewSet, monnify_webhook, payment_options,
    paystack_webhook,
)

router = DefaultRouter()
router.register('gateways', PaymentGatewayConfigViewSet, basename='gateway')
router.register('bank-accounts', MerchantBankAccountViewSet, basename='merchant-bank-account')
router.register('links', PaymentLinkViewSet, basename='payment-link')
router.register('virtual-accounts', VirtualAccountViewSet, basename='virtual-account')
router.register('transfer-claims', BankTransferClaimViewSet, basename='transfer-claim')
router.register('settlement-batches', SettlementBatchViewSet, basename='settlement-batch')
router.register('settlements', SettlementLineViewSet, basename='settlement-line')
router.register('gateway-settlements', GatewaySettlementViewSet, basename='gateway-settlement')

urlpatterns = [
    path('options/', payment_options, name='payment-options'),
    path('', include(router.urls)),
    path('webhook/paystack/', paystack_webhook, name='paystack-webhook'),
    path('webhook/monnify/', monnify_webhook, name='monnify-webhook'),
    # The same two, with the business named, so only its own secret is checked.
    path('webhook/paystack/<uuid:org_id>/', paystack_webhook, name='paystack-webhook-merchant'),
    path('webhook/monnify/<uuid:org_id>/', monnify_webhook, name='monnify-webhook-merchant'),
]
