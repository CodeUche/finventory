from django.urls import include, path
from rest_framework.routers import DefaultRouter
from .refund_views import RefundPayoutViewSet, RefundRequestViewSet
from .views import InvoiceFolderViewSet, InvoiceViewSet, LocationViewSet, RecurringInvoiceViewSet, SaleReturnViewSet

router = DefaultRouter()
router.register("folders", InvoiceFolderViewSet, basename="invoice-folder")
router.register("invoices", InvoiceViewSet, basename="invoice")
router.register("locations", LocationViewSet, basename="location")
router.register("recurring", RecurringInvoiceViewSet, basename="recurring-invoice")
router.register("returns", SaleReturnViewSet, basename="sale-return")
router.register("refund-requests", RefundRequestViewSet, basename="refund-request")
router.register("refund-payouts", RefundPayoutViewSet, basename="refund-payout")
urlpatterns = [path("", include(router.urls))]
