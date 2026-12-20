from django.apps import AppConfig


class MobileConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.mobile"
    label = "mobile"
    verbose_name = "Phone app access"

    def ready(self):
        from corsheaders.signals import check_request_enabled

        from .cors import allow_phone_origin
        check_request_enabled.connect(allow_phone_origin, dispatch_uid="mobile_cors_phone_origin")
