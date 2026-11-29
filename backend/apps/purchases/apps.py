from django.apps import AppConfig


class PurchasesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.purchases"
    label = "purchases"
    verbose_name = "Purchases"

    def ready(self):
        from . import control_checks  # noqa: F401  (registers the daily GRNI and WHT Payable checks)
