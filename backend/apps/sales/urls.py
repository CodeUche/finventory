from django.urls import include, path
from rest_framework.routers import DefaultRouter
from .refund_views import RefundPayoutViewSet, RefundRequestViewSet
from .cash_views import BankDepositViewSet, ChequeViewSet, WithholdingViewSet
from .views import InvoiceFolderViewSet, InvoiceViewSet, LocationViewSet, RecurringInvoiceViewSet, SaleReturnViewSet

router = DefaultRouter()
router.register("folders", InvoiceFolderViewSet, basename="invoice-folder")
router.register("invoices", InvoiceViewSet, basename="invoice")
router.register("locations", LocationViewSet, basename="location")
router.register("recurring", RecurringInvoiceViewSet, basename="recurring-invoice")
router.register("returns", SaleReturnViewSet, basename="sale-return")
router.register("refund-requests", RefundRequestViewSet, basename="refund-request")
router.register("refund-payouts", RefundPayoutViewSet, basename="refund-payout")
# 0.4.3 cash handling
router.register("withholding", WithholdingViewSet, basename="sale-withholding")
router.register("cheques", ChequeViewSet, basename="sale-cheque")
router.register("bank-deposits", BankDepositViewSet, basename="sale-bank-deposit")
urlpatterns = [path("", include(router.urls))]
