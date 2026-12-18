"""
Last line of defence for phone replies: a reply to a phone pass must be JSON.

The trimming renderer only sees replies built by DRF. A view that returns a plain file (a CSV or
Excel export, a PDF) skips it. This guard looks at the finished reply of any request that carries
a phone entry and replaces anything that is not JSON with a 403, so no file can leave by accident.
"""

import json

from django.http import HttpResponse


class MobileResponseGuardMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if getattr(request, "mobile_entry", None) is None:
            return response
        content_type = (response.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type == "application/json" and not response.has_header("Content-Disposition"):
            return response
        body = {"error": {"code": "mobile_endpoint_not_allowed",
                          "message": "That is not available in the phone app.", "detail": None}}
        return HttpResponse(json.dumps(body), status=403, content_type="application/json")
