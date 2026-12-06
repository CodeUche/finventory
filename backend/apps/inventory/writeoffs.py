"""
Casualty write-offs need a second person (security finding F6).

    * An owner may approve their own write-off. It is flagged "self-approved" in the audit log.
    * Anyone else (a manager, an admin) raises a REQUEST. Nothing moves until a different owner or
      admin approves it. The person who asked can never approve it.
    * If the person asking is the only owner/admin there is nobody else to ask, so (as with bills and
      journals, see apps.core.approvals) it goes through and is flagged "sole approver".

The stock and the ledger are only touched in approve() / the immediate path, through the one
InventoryService.adjust_stock that every write-off already used.
"""
from django.db import transaction
from django.utils import timezone

from apps.core.approvals import SELF_APPROVED_NOTE, other_approvers

from .models import StockWriteOffRequest
from .services import InventoryService


def _audit(actor, organisation, obj_id, text, changes, request=None):
    from apps.core.models import AuditLog
    try:
        AuditLog.log(action=AuditLog.UPDATE, user=actor, organisation=organisation,
                     model_name="StockWriteOff", object_id=str(obj_id), object_repr=text,
                     changes=changes, request=request)
    except Exception as exc:  # an unaudited approval is not an approval
        raise ValueError(f"Could not record this in the audit trail, so it was not done. Try again. ({exc})") from exc


def _role(user, organisation):
    from apps.tenancy.models import Membership
    m = Membership.objects.filter(user=user, organisation=organisation, is_active=True).first()
    return m.role if m else ""


@transaction.atomic
def submit(organisation, user, *, product, warehouse, quantity, reason, reason_code, attachment, request=None):
    """Returns ("done", StockMovement) or ("pending", StockWriteOffRequest)."""
    InventoryService.check_casualty_input(quantity, reason, attachment)
    role = _role(user, organisation)
    others = other_approvers(organisation, user)
    if role == "owner" or not others:
        note = SELF_APPROVED_NOTE if role != "owner" else "Self-approved (owner)"
        movement = InventoryService.adjust_stock(
            organisation=organisation, product=product, warehouse=warehouse, quantity=quantity, reason=reason,
            created_by=user, reason_code=reason_code, approved_by=user, attachment=attachment)
        _audit(user, organisation, movement.id, note,
               {"approval": {"old": None, "new": note}, "self_approved": {"old": None, "new": True},
                "quantity": {"old": None, "new": str(quantity)}, "reason_code": {"old": None, "new": reason_code}},
               request)
        return "done", movement
    req = StockWriteOffRequest.objects.create(
        organisation=organisation, product=product, warehouse=warehouse, quantity=quantity, reason=reason,
        reason_code=reason_code, attachment=attachment, requested_by=user)
    _audit(user, organisation, req.id, "Casualty write-off requested",
           {"status": {"old": None, "new": "pending"}, "quantity": {"old": None, "new": str(quantity)},
            "reason_code": {"old": None, "new": reason_code}}, request)
    return "pending", req


def _pending(req_id, organisation):
    req = (StockWriteOffRequest.objects.select_for_update()
           .select_related("product", "warehouse").filter(pk=req_id, organisation=organisation).first())
    if req is None:
        return None
    if req.status != StockWriteOffRequest.Status.PENDING:
        raise ValueError("This write-off has already been dealt with.")
    return req


@transaction.atomic
def approve(req_id, organisation, approver, request=None):
    req = _pending(req_id, organisation)
    if req is None:
        return None
    if req.requested_by_id == approver.pk:
        raise ValueError("You asked for this write-off, so someone else must approve it.")
    movement = InventoryService.adjust_stock(
        organisation=organisation, product=req.product, warehouse=req.warehouse, quantity=req.quantity,
        reason=req.reason, created_by=req.requested_by or approver, reason_code=req.reason_code,
        approved_by=approver, attachment=req.attachment)
    req.status = StockWriteOffRequest.Status.APPROVED
    req.decided_by = approver
    req.decided_at = timezone.now()
    req.movement = movement
    req.save(update_fields=["status", "decided_by", "decided_at", "movement", "updated_at"])
    _audit(approver, organisation, req.id, "Casualty write-off approved",
           {"status": {"old": "pending", "new": "approved"}}, request)
    return req


@transaction.atomic
def reject(req_id, organisation, approver, note="", request=None):
    req = _pending(req_id, organisation)
    if req is None:
        return None
    req.status = StockWriteOffRequest.Status.REJECTED
    req.decided_by = approver
    req.decided_at = timezone.now()
    req.decision_note = (note or "")[:300]
    req.save(update_fields=["status", "decided_by", "decided_at", "decision_note", "updated_at"])
    _audit(approver, organisation, req.id, "Casualty write-off rejected",
           {"status": {"old": "pending", "new": "rejected"}}, request)
    return req
