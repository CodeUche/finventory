"""
API-level idempotency for money-moving endpoints (sale, payment, refund, store-credit
top-up, void).

The rule: the idempotency key and the business record are written in ONE database
transaction. Either both exist or neither does. So a crash between "the sale
committed" and "we told the client" can no longer happen -- if the sale is in the
books, the key that produced it is saved with it, and a retry is answered with the
saved result instead of making a second sale.

Usage in a view:

    def create(self, request, *args, **kwargs):
        return self.idempotent(request, "invoice:create", lambda: self._create_inner(request))

The client sends:
    Idempotency-Key: <client-generated UUID or random string, max 128 chars>

How it works
  * the key row is inserted first, inside the transaction, under a unique constraint
    on (organisation, key). A second copy arriving while the first is still running
    waits on that constraint (Postgres), then finds the saved result and replays it.
  * the work runs inside the same transaction; on success the response is stored on
    the key row and everything commits together.
  * a response that is not a success (validation error, refusal) rolls the whole
    transaction back, key row included, so a corrected retry with the same key can go
    through.
  * the same key with a DIFFERENT body is a 409 (a key is for one request only).
  * keys are kept for 7 days: a save queued on a device can be replayed long after
    the first attempt reached the server, but personal data is not kept longer than that.
  * views holding personal data (payroll) set `idempotent_slim = True`: only the status and the
    created record's id are stored, never the response body. No header = idempotency skipped.

Viewsets that use TenantFilterMixin can opt actions in without calling this directly:
    idempotent_actions = ("create", "pay")
"""

import hashlib
import json
import logging
from datetime import timedelta

from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.response import Response

logger = logging.getLogger(__name__)

_TTL_HOURS = 24 * 7
_MAX_KEY_LEN = 255      # the client's key is hashed before it is stored, so its length cannot overflow the column
SUCCESS_STATUSES = (200, 201, 202, 204)


def _plain_key(action: str, org_id, raw_key: str, user_id=None) -> str:
    """The stored key as older code wrote it (the client's text as it was). Only used to honour
    rows written before keys were hashed, during a rolling deploy."""
    if user_id is not None:
        return f"{action}:{org_id}:{user_id}:{raw_key}"
    return f"{action}:{org_id}:{raw_key}"


def scoped_key(action: str, org_id, raw_key: str, user_id=None) -> str:
    """The stored key: namespaced by action, organisation (and user), so one
    business's saved response can never be replayed in another. The client's own
    text is hashed (SHA-256), so a long key cannot overflow the column and is not kept."""
    digest = hashlib.sha256((raw_key or "").encode("utf-8")).hexdigest()
    return _plain_key(action, org_id, digest, user_id)


def _file_digest(f) -> str:
    h = hashlib.sha256()
    try:
        for chunk in f.chunks():
            h.update(chunk)
        if hasattr(f, "seek"):
            f.seek(0)
    except Exception:
        h.update(str(getattr(f, "size", "")).encode())
    return h.hexdigest()


def _body_hash(request) -> str:
    try:
        payload = json.dumps(request.data, sort_keys=True, default=str)
    except Exception:
        payload = ""
    files = getattr(request, "FILES", None)
    try:
        if files:
            # multipart: the file contents count, not just the file name
            parts = sorted((name, _file_digest(f)) for name, f in files.items())
            payload += "|files:" + json.dumps(parts)
    except Exception:
        pass
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _conflict(message):
    return Response({"error": message}, status=409)


def _replay(record, body_hash):
    """The response to give for a key that already has a row."""
    if record.response_status == 0:
        # a reservation left by older code that is still running
        return _conflict("This request is already being processed. Wait a moment before retrying.")
    payload = json.loads(record.response_body)
    if isinstance(payload, dict) and payload.get("__idem__"):
        if payload.get("hash") != body_hash:
            return _conflict("This Idempotency-Key was already used for a different request.")
        if payload.get("slim"):
            data = {"id": payload.get("id"), "idempotent_replay": True}
        else:
            data = payload.get("data")
    else:                       # a record saved before keys carried a body hash
        data = payload
    return Response(data, status=record.response_status)


def run_idempotent(request, action: str, work, slim: bool = False):
    """Run work() (returns a DRF Response) once per Idempotency-Key.

    work() runs inside the same transaction that stores the key and its result.
    """
    from apps.core.models import IdempotencyRecord

    raw_key = request.headers.get("Idempotency-Key", "").strip()
    org = getattr(request, "organisation", None)
    if not raw_key or len(raw_key) > _MAX_KEY_LEN or org is None:
        return work()

    key = scoped_key(action, org.id, raw_key, request.user.id)
    body_hash = _body_hash(request)

    # A row left by older code (key without the user in it, claimed before the work and
    # saved after): honour it during a rolling deploy, so a retry is not run twice.
    legacy = IdempotencyRecord.objects.filter(
        user_id=request.user.id,
        key__in=[scoped_key(action, org.id, raw_key), _plain_key(action, org.id, raw_key),
                 _plain_key(action, org.id, raw_key, request.user.id)],
    ).first()
    if legacy is not None and (legacy.expires_at > timezone.now() or legacy.response_status == 0):
        return _replay(legacy, body_hash)

    for _attempt in range(2):
        with transaction.atomic():
            record = None
            try:
                with transaction.atomic():       # savepoint: a duplicate key must not poison the outer transaction
                    record = IdempotencyRecord.objects.create(
                        user_id=request.user.id, organisation_id=org.id, key=key,
                        response_body="", response_status=0,
                        expires_at=timezone.now() + timedelta(hours=_TTL_HOURS),
                    )
            except IntegrityError:
                record = None
            if record is None:
                existing = IdempotencyRecord.objects.filter(organisation_id=org.id, key=key).first()
                if existing is None:
                    # the other transaction rolled back after we collided: go round again
                    continue
                if existing.expires_at <= timezone.now() and existing.response_status != 0:
                    existing.delete()
                    continue
                return _replay(existing, body_hash)

            try:
                response = work()
            except BaseException:
                transaction.set_rollback(True)
                raise
            if response.status_code in SUCCESS_STATUSES:
                data = getattr(response, "data", None)
                if slim:
                    rid = data.get("id") if isinstance(data, dict) else None
                    stored = {"__idem__": True, "hash": body_hash, "slim": True, "id": rid}
                else:
                    stored = {"__idem__": True, "hash": body_hash, "data": data}
                record.response_body = json.dumps(stored, cls=DjangoJSONEncoder)
                record.response_status = response.status_code
                record.save(update_fields=["response_body", "response_status"])
            else:
                transaction.set_rollback(True)   # nothing happened: free the key for a corrected retry
            return response
    return _conflict("This request is already being processed. Wait a moment before retrying.")


class IdempotencyMixin:
    """DRF ViewSet / APIView mixin: `self.idempotent(request, action, work)`."""

    def idempotent(self, request, action: str, work):
        return run_idempotent(request, action, work)
