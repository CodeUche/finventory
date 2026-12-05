from django.apps import AppConfig


class CustomersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.customers"
    label = "customers"
    verbose_name = "Customers"

    def ready(self):
        from . import control_checks  # noqa: F401  (registers the store-credit and refunds-payable checks)
