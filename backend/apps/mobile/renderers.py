"""
Cuts every reply to a phone pass down to the fields the phone is allowed to see.

It applies ONLY to a request that carries a phone session (the gate sets request.mobile_entry);
everyone else gets plain JSON exactly as before. It fails closed: a key that is not on the
entry's whitelist is removed, an entry with no usable whitelist returns nothing, and an
unexpected reply shape returns nothing. Error replies pass through (they carry no records).
"""

from rest_framework.renderers import JSONRenderer

from .allowlist import PASS_THROUGH

_PAGE_KEYS = ("count", "next", "previous")


def _trim_record(record, spec):
    if not isinstance(record, dict):
        return None
    if isinstance(spec, dict):
        out = {}
        for key, sub in spec.items():
            if key not in record:
                continue
            value = record[key]
            out[key] = value if sub is None else trim(value, sub)
        return out
    return {key: record[key] for key in spec if key in record}


def trim(data, spec):
    """Cut `data` (a record, a list of records, or a page of records) to `spec`."""
    if spec == PASS_THROUGH:
        return data
    if isinstance(data, list):
        return [_trim_record(item, spec) for item in data]
    if isinstance(data, dict):
        if isinstance(data.get("results"), list) and "results" not in (spec if isinstance(spec, (tuple, dict)) else ()):
            page = {k: data[k] for k in _PAGE_KEYS if k in data}
            page["results"] = [_trim_record(item, spec) for item in data["results"]]
            return page
        return _trim_record(data, spec)
    return None


class MobileAwareJSONRenderer(JSONRenderer):
    def render(self, data, accepted_media_type=None, renderer_context=None):
        ctx = renderer_context or {}
        request = ctx.get("request")
        response = ctx.get("response")
        entry = getattr(request, "mobile_entry", None) if request is not None else None
        if entry is not None and response is not None and response.status_code < 400 and data is not None:
            spec = entry.output
            data = None if spec is None else trim(data, spec)
        return super().render(data, accepted_media_type, renderer_context)
