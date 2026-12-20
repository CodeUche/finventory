"""
Cross-origin rule for the Android app.

The Capacitor WebView runs from https://localhost and calls the API on another host, so the
browser asks first (a preflight). The desktop origins are in CORS_ALLOWED_ORIGINS and stay exactly
as they were. https://localhost is NOT added there, because that would also open every desktop
route to any page served from a local https address. Instead this rule lets MOBILE_CORS_ORIGINS in
for the phone address space ONLY (/api/v1/mobile/), by answering django-cors-headers' per-request
check. Exact origin match, exact path prefix, nothing else.
"""

from django.conf import settings

MOBILE_PATH_PREFIX = "/api/v1/mobile/"


def allow_phone_origin(sender, request, **kwargs):
    origin = request.headers.get("origin")
    if not origin or not request.path_info.startswith(MOBILE_PATH_PREFIX):
        return False
    return origin in tuple(getattr(settings, "MOBILE_CORS_ORIGINS", ()))
