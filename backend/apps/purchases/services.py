"""Purchase order service: receive stock from suppliers."""

import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.inventory.models import Batch
from apps.inventory.services import InventoryService

from .models import PurchaseOrder, PurchaseOrderItem

logger = logging.getLogger(__name__)


class PurchaseService:

    @staticmethod
    def _line_net(item, qty):
        """Net value (after the line's discount, before VAT) of `qty` units."""
        gross = Decimal(str(qty)) * Decimal(str(item.unit_cost))
        return gross - gross * Decimal(str(item.discount_percent or 0)) / Decimal("100")

    @staticmethod
    def _ordered_net_value(po) -> Decimal:
        return sum((PurchaseService._line_net(i, i.quantity_ordered) for i in po.items.all()), Decimal("0"))

    @staticmethod
    def _received_net_value(po) -> Decimal:
        return sum((PurchaseService._line_net(i, i.quantity_received) for i in po.items.all()), Decimal("0"))

    @staticmethod
    @transaction.atomic
    def receive_purchase_order(po: PurchaseOrder, received_items: list[dict], received_by, receipt_date=None) -> PurchaseOrder:
        """
        Record receipt of goods for a purchase order.

        Args:
            received_items: List of {item_id, quantity_received, batch_number, expiry_date}

        - Triggers stock inward movements via InventoryService.
        - Posts DR Inventory / CR Goods Received Not Invoiced at net value, with NO VAT: input VAT
          needs the supplier's tax invoice and is booked when the bill is recorded
          (PurchaseInvoiceService.record). No bill is made here.
        - ``receipt_date`` is the day the goods arrived (default today); the receipt entry is dated then.
        """
        receipt_date = receipt_date or timezone.localdate()
        # refused before any stock moves
        from apps.accounting.services import AccountingService
        AccountingService.assert_period_open(
            po.organisation, AccountingService._coerce_date(receipt_date), received_by,
            ref=str(po.id), source='po_receipt')
        # A closed order cannot take delivery. Without this, receiving could be
        # replayed against an already-received PO and add the stock again, each
        # call also re-running _upsert_bill_for_po and inflating AP with it.
        # quick_receive() checked this; the plain receive() path did not, so the
        # guard lives here where both share it (NEW-12).
        closed = {
            PurchaseOrder.Status.RECEIVED,
            PurchaseOrder.Status.CLOSED,
            PurchaseOrder.Status.CANCELED,
        }
        if po.status in closed:
            raise ValueError(
                f"This purchase order is already {po.status} and cannot receive "
                f"more goods."
            )

        all_received = True
        batch_subtotal = Decimal("0")  # net of discount, excl. VAT
        batch_tax = Decimal("0")
        to_stock = []   # (item, qty, batch, net value) recorded after delivery is allocated
        net_before = PurchaseService._received_net_value(po)  # value received by earlier receipts

        for item_data in received_items:
            try:
                item = PurchaseOrderItem.objects.select_for_update().get(
                    id=item_data["item_id"], purchase_order=po
                )
            except PurchaseOrderItem.DoesNotExist:
                continue

            qty = Decimal(str(item_data["quantity_received"]))

            # Cap at what is actually outstanding. quantity_received was
            # previously incremented by whatever the caller sent, so a single
            # request could book 9,999 units against an order of 10 — inflating
            # both stock and the supplier bill, with no upper bound and no error.
            outstanding = Decimal(str(item.quantity_ordered)) - Decimal(str(item.quantity_received))
            if qty > outstanding:
                raise ValueError(
                    f"Cannot receive {qty} of {item.product.name}: only "
                    f"{outstanding} outstanding on this order."
                )

            item.quantity_received += qty
            item.save(update_fields=["quantity_received", "updated_at"])

            # Apply this line's discount/VAT rate to the quantity actually
            # received now — a partial receive only bills for what came in.
            gross = qty * Decimal(str(item.unit_cost))
            discount_amt = (gross * Decimal(str(item.discount_percent or 0)) / Decimal("100")).quantize(Decimal("0.01"))
            net = gross - discount_amt
            tax_amt = (net * Decimal(str(item.tax_rate or 0)) / Decimal("100")).quantize(Decimal("0.01"))
            batch_subtotal += net
            batch_tax += tax_amt

            # Create/update batch record
            batch = None
            if item_data.get("batch_number"):
                batch, _ = Batch.objects.get_or_create(
                    organisation=po.organisation,
                    product=item.product,
                    warehouse=po.warehouse,
                    batch_number=item_data["batch_number"],
                    defaults={
                        "quantity": qty,
                        "unit_cost": item.unit_cost,
                        "expiry_date": item_data.get("expiry_date"),
                    },
                )
                if not _:
                    batch.quantity += qty
                    batch.save(update_fields=["quantity", "updated_at"])

            to_stock.append((item, qty, batch, net))

            if not item.is_fully_received:
                all_received = False

        # Delivery / freight is part of the cost of what was bought (IFRS for
        # SMEs Section 13). Spread it over receipts by value received, using a
        # running total so partial receipts add up to exactly the PO's charge:
        # the last receipt takes whatever rounding remains.
        delivery_total = Decimal(str(po.delivery_amount or 0))
        po_net = PurchaseService._ordered_net_value(po)
        delivery_share = Decimal("0")
        if delivery_total > 0 and po_net > 0:
            net_after = PurchaseService._received_net_value(po)   # same basis as net_before
            def _cum(net_value):
                return (delivery_total * min(net_value, po_net) / po_net).quantize(Decimal("0.01"))
            delivery_share = _cum(net_after) - _cum(net_before)

        for item, qty, batch, net in to_stock:
            item_delivery = (delivery_share * net / batch_subtotal) if batch_subtotal > 0 else Decimal("0")
            InventoryService.record_movement(
                organisation=po.organisation,
                product=item.product,
                warehouse=po.warehouse,
                quantity=qty,
                movement_type="purchase_in",
                # Landed cost: the supplier price plus this item's share of delivery.
                unit_cost=Decimal(str(item.unit_cost)) + (item_delivery / qty if qty else Decimal("0")),
                reference=po.po_number,
                batch=batch,
                created_by=received_by,
            )
        batch_subtotal += delivery_share   # the bill and the Inventory debit carry it too

        po.status = (
            PurchaseOrder.Status.RECEIVED if all_received
            else PurchaseOrder.Status.PARTIALLY_RECEIVED
        )
        po.received_date = timezone.now().date() if all_received else po.received_date
        po.save(update_fields=["status", "received_date", "updated_at"])

        # Goods Received Not Invoiced (no bill, no VAT) or, for a PO billed first, the transit clearing.
        if po.supplier_id and batch_subtotal > 0:
            _post_goods_received(po, batch_subtotal, received_by, receipt_date)

        logger.info("PO %s received by %s", po.po_number, received_by)
        return po

    @staticmethod
    @transaction.atomic
    def convert_to_bill(po: PurchaseOrder, created_by) -> "PurchaseOrder":
        """
        Bill the supplier for this PO's full ordered value BEFORE any goods
        have been physically received — the supplier invoice arrived first,
        which is the normal case on credit terms. This is a workflow choice
        distinct from receive_purchase_order:

          PO      = a commitment to buy — no GL entry, nothing owed yet.
          Bill     = a liability — money is now owed to the supplier,
                     whether or not the goods have arrived.
          Receipt = stock arriving in the warehouse — a physical fact,
                     independent of whether the invoice has been paid.

        Posts DR goods_in_transit_account (a clearing account — falls back to
        inventory_account if unmapped) [+ DR VAT input if any] / CR Accounts
        Payable, for the PO's full subtotal/tax (nothing has been received
        yet, so there is no partial-batch quantity to prorate against).

        Marks the PO billed_before_receipt so a LATER physical receipt (goods
        do eventually turn up) does not bill the supplier a second time for
        the same PO — see _upsert_bill_for_po's early branch. That later
        receipt still records real stock movements and still moves the value
        out of the clearing account into Inventory; it just does not touch
        the Bill or Accounts Payable again.
        """
        from apps.accounting.services import AccountingService, AccountMappingService, safe_post_gl
        from apps.bills.models import Bill, BillItem

        closed = {
            PurchaseOrder.Status.RECEIVED,
            PurchaseOrder.Status.CLOSED,
            PurchaseOrder.Status.CANCELED,
        }
        if po.status in closed:
            raise ValueError(f"This purchase order is already {po.status} and cannot be converted to a bill.")
        if not po.supplier_id:
            raise ValueError("This purchase order has no supplier and cannot be billed.")
        if Bill.objects.filter(organisation=po.organisation, source_purchase_order=po).exists():
            raise ValueError(
                "This purchase order already has a bill. Use Receive Goods to add a further "
                "receipt to it instead of converting again."
            )

        # Use the PO's own authoritative components — subtotal is gross (before
        # discount), so discount and delivery must both be folded in here.
        # Bill has no separate discount/delivery fields, so net_goods carries
        # both into the single "goods" value the bill and journal share;
        # net_goods + tax always equals po.total_amount by construction.
        subtotal = Decimal(str(po.subtotal or 0))
        discount = Decimal(str(po.discount_amount or 0))
        tax = Decimal(str(po.tax_amount or 0))
        delivery = Decimal(str(po.delivery_amount or 0))
        net_goods = subtotal - discount + delivery
        total = net_goods + tax
        if total <= 0:
            raise ValueError("This purchase order has no value to bill.")

        today = timezone.now().date()
        bill = Bill.objects.create(
            organisation=po.organisation,
            supplier=po.supplier,
            status=Bill.RECEIVED,
            issue_date=today,
            due_date=today + timedelta(days=30),
            reference=po.po_number,
            source_purchase_order=po,
            subtotal=net_goods,
            tax_amount=tax,
            total_amount=total,
            amount_due=total,
            notes=f"Converted from PO {po.po_number} — supplier invoice received before goods",
            created_by=created_by,
        )
        BillItem.objects.create(
            organisation=po.organisation,
            bill=bill,
            description=f"Billed against {po.po_number} (goods not yet received)",
            quantity=Decimal("1"),
            unit_cost=net_goods,
            line_total=net_goods,
            vat_amount=tax,
        )

        po.billed_before_receipt = True
        po.save(update_fields=["billed_before_receipt", "updated_at"])

        def _post():
            _post_convert_journal(po, bill, today, created_by)

        safe_post_gl(_post, model_instance=bill)
        logger.info("PO %s converted to bill %s by %s (pre-receipt)", po.po_number, bill.bill_number, created_by)
        return po


def q2(value):
    return Decimal(str(value)).quantize(Decimal("0.01"))


def grni_value_for(po, po_item, qty):
    """What a receipt of ``qty`` of this line put into Goods Received Not Invoiced: the line's net
    value (after discount, before VAT) plus its share of the order's delivery charge."""
    qty = Decimal(str(qty))
    net = q2(PurchaseService._line_net(po_item, qty))
    delivery_total = Decimal(str(po.delivery_amount or 0))
    po_net = PurchaseService._ordered_net_value(po)
    delivery = q2(delivery_total * net / po_net) if delivery_total > 0 and po_net > 0 else Decimal("0")
    return net + delivery


def add_cost_to_received_stock(po_item, amount):
    """A price difference or VAT that is added to the cost of goods that were already received:
    raise the stock's average cost so the stock valuation keeps agreeing with the Inventory account.
    If none of it is on hand any more the value stays in Inventory (nothing to spread it over)."""
    from apps.inventory.models import StockItem
    po = po_item.purchase_order
    si = StockItem.objects.select_for_update().filter(
        organisation=po.organisation, product=po_item.product, warehouse=po.warehouse).first()
    amount = Decimal(str(amount))
    if si is None or si.quantity_on_hand <= 0 or amount == 0:
        return
    si.average_cost = Decimal(str(si.average_cost)) + amount / Decimal(str(si.quantity_on_hand))
    si.save(update_fields=["average_cost", "updated_at"])


def _plain_gl_error(exc):
    return ValueError("The ledger has no account for %s yet. Set it up in Accounting settings, then try again." % exc.role)


def _post_goods_received(po, batch_subtotal, received_by, receipt_date):
    """Book one receipt of goods (0.4.3).

    Goods bought on a purchase order that the supplier has NOT invoiced yet:
        DR Inventory   CR Goods Received Not Invoiced (GRNI)    at net value. NO VAT: input VAT needs
        the supplier's tax invoice, so it is booked when the bill arrives.
    The supplier's bill later clears GRNI (PurchaseService.record_supplier_invoice).

    A PO that was billed BEFORE its goods arrived (convert_to_bill) already has its liability: this
    receipt only moves the value out of the goods-in-transit account into Inventory."""
    from apps.accounting.exceptions import GLAccountNotConfigured
    from apps.accounting.foundation_accounts import grni_account
    from apps.accounting.models import JournalEntry
    from apps.accounting.services import AccountingService, AccountMappingService

    zero = Decimal("0")
    try:
        inv_acct = AccountMappingService.resolve(po.organisation, "inventory_account")
        if po.billed_before_receipt:
            from apps.bills.models import Bill
            bill = Bill.objects.filter(organisation=po.organisation, source_purchase_order=po).first()
            transit_acct = AccountMappingService.get_or_create_mapping(po.organisation).goods_in_transit_account \
                or inv_acct
            if transit_acct.id == inv_acct.id:
                # No clearing account configured: convert_to_bill already debited plain Inventory.
                return
            # VAT that the bill added to cost sits in the same account; move its share too.
            net_goods = Decimal(str(bill.subtotal or 0)) if bill else zero
            to_cost = sum((Decimal(str(i.vat_to_cost or 0)) for i in bill.items.all()), zero) if bill else zero
            amount = batch_subtotal + (q2(batch_subtotal * to_cost / net_goods) if net_goods > 0 and to_cost > 0 else zero)
            receipt_seq = JournalEntry.objects.filter(
                organisation=po.organisation, source_type="po_receipt_clearing",
                source_ref__startswith=f"{po.id}:",
            ).count() + 1
            AccountingService.post_journal_entry(
                po.organisation, f"Goods received against pre-billed PO {po.po_number}", receipt_date,
                [(inv_acct, amount, zero), (transit_acct, zero, amount)],
                received_by, ref=po.po_number, source_type="po_receipt_clearing",
                source_ref=f"{po.id}:{receipt_seq}",
            )
            return
        # Per-receipt ref: the journal is idempotent on (source_type, source_ref), so a bare po.id would
        # post the first partial receipt and drop every later one.
        prior = JournalEntry.objects.filter(
            organisation=po.organisation, source_type="po_receipt",
        ).filter(Q(source_ref=str(po.id)) | Q(source_ref__startswith=f"{po.id}:")).count()
        AccountingService.post_journal_entry(
            po.organisation, f"Goods received {po.po_number} (not yet invoiced)", receipt_date,
            [(inv_acct, batch_subtotal, zero), (grni_account(po.organisation), zero, batch_subtotal)],
            received_by, ref=po.po_number, source_type="po_receipt",
            source_ref=str(po.id) if prior == 0 else f"{po.id}:{prior + 1}",
        )
    except GLAccountNotConfigured as exc:
        raise _plain_gl_error(exc)
    if not po.billed_before_receipt:
        po.grni_value_received = Decimal(str(po.grni_value_received or 0)) + batch_subtotal
        if po.first_receipt_date is None:
            po.first_receipt_date = receipt_date
        po.save(update_fields=["grni_value_received", "first_receipt_date", "updated_at"])


def _post_convert_journal(po, bill, entry_date, user):
    """DR goods-in-transit (or Inventory) [+ DR Input VAT for the CLAIMABLE part] / CR AP for a PO billed
    before receipt. VAT that is not claimable is added to the goods-in-transit debit (cost).
    Idempotent on ("po_convert_to_bill", po.id). Shared by convert_to_bill and the GL Health retry."""
    from apps.accounting.services import AccountingService, AccountMappingService
    from apps.tax import input_vat

    zero = Decimal("0")
    net_goods = Decimal(str(bill.subtotal or 0))
    total = Decimal(str(bill.total_amount or 0))
    splits = input_vat.booked_split(bill) or input_vat.split_bill(po.organisation, bill)
    claimable = sum((s.claimable for s in splits), zero)
    to_cost = sum((s.to_cost for s in splits), zero)
    transit_acct = AccountMappingService.get_or_create_mapping(po.organisation).goods_in_transit_account \
        or AccountMappingService.resolve(po.organisation, "inventory_account")
    ap_acct = AccountingService._resolve_party_account(
        po.organisation, po.supplier, 'payable_account', 'accounts_payable', '2001')
    lines = [
        (transit_acct, net_goods + to_cost, zero),
        (ap_acct, zero, total),
    ]
    if claimable > zero:
        vat_acct = AccountMappingService.resolve(po.organisation, "vat_input_account")
        lines.append((vat_acct, claimable, zero))
    entry = AccountingService.post_journal_entry(
        po.organisation,
        f"Bill converted from PO {po.po_number} (pre-receipt)",
        entry_date,
        lines,
        user,
        ref=po.po_number,
        source_type="po_convert_to_bill",
        source_ref=str(po.id),
    )
    if not getattr(bill, "vat_split_booked", False):
        input_vat.persist_split(bill, splits)
    return entry


def retry_po_bill_journal(bill, user=None):
    """
    GL Health "Retry" for a bill that was made by "Convert to bill" before the goods arrived.

    The entry is the PO's own (po_convert_to_bill), never post_bill_approved_journal: posting that as
    well would book the cost twice. The post is idempotent on the PO, so a retry after a successful
    post is a no-op. Raises on failure (the caller wraps it in safe_post_gl).
    """
    po = bill.source_purchase_order
    return _post_convert_journal(po, bill, bill.issue_date, user)


class PurchaseInvoiceService:
    """The supplier's invoice for goods that were received earlier (clears Goods Received Not Invoiced)."""

    @staticmethod
    def received_not_invoiced(organisation):
        """Purchase orders with goods received that the supplier has not invoiced yet."""
        from django.db.models import F
        pos = (PurchaseOrder.objects.filter(organisation=organisation, supplier__isnull=False,
                                            billed_before_receipt=False,
                                            grni_value_received__gt=F("grni_value_billed"))
               .select_related("supplier").prefetch_related("items__product").order_by("first_receipt_date", "po_number"))
        today = timezone.localdate()
        rows = []
        for po in pos:
            outstanding = Decimal(str(po.grni_value_received)) - Decimal(str(po.grni_value_billed))
            if outstanding < Decimal("0.005"):
                continue
            lines = [
                {"po_item_id": str(i.id), "product_name": i.product.name,
                 "quantity": str(i.quantity_not_invoiced)}
                for i in po.items.all() if i.quantity_not_invoiced > 0
            ]
            rows.append({
                "purchase_order_id": str(po.id), "po_number": po.po_number,
                "supplier_id": str(po.supplier_id), "supplier_name": po.supplier.name,
                "first_received_on": str(po.first_receipt_date) if po.first_receipt_date else None,
                "days_waiting": (today - po.first_receipt_date).days if po.first_receipt_date else None,
                "value_not_invoiced": str(q2(outstanding)),
                "lines": lines,
            })
        return rows

    @staticmethod
    def proposal(po, reference=""):
        """What the supplier's invoice should look like if it matches the order: one line per item with
        goods received but not invoiced, at the order price, with VAT at the order's rate and the
        default 'VAT claimable?' answer for this supplier."""
        from apps.tax import input_vat
        registered = bool(po.organisation.charges_vat)
        out = []
        for it in po.items.select_related("product"):
            qty = it.quantity_not_invoiced
            if qty <= 0 or po.billed_before_receipt:
                continue
            g = grni_value_for(po, it, qty)
            net = q2(PurchaseService._line_net(it, qty))
            vat = q2(net * Decimal(str(it.tax_rate or 0)) / Decimal("100"))
            d = input_vat.decide(registered, po.supplier, reference=reference)
            out.append({
                "po_item_id": str(it.id), "product_name": it.product.name, "quantity": str(qty),
                "unit_cost": str((g / qty).quantize(Decimal("0.0001"))), "line_net": str(g),
                "vat_amount": str(vat), "tax_rate": str(it.tax_rate or 0),
                "default_claimable": d.claimable,
                "default_reason": d.code, "default_reason_text": d.text,
            })
        return out

    @staticmethod
    @transaction.atomic
    def record(po, lines, issue_date, due_date, reference, user, notes=""):
        """Record the supplier's invoice against goods already received.

        lines: [{po_item_id, quantity, unit_cost?, vat_amount?, vat_claimable?, vat_reason?}]
        Posts: DR GRNI (what the receipt booked), DR/CR Inventory (price difference), DR Input VAT or
        Inventory (VAT that is not claimable), CR Accounts Payable. Returns the Bill."""
        from apps.bills.models import Bill
        from apps.bills.services import BillService

        if po.billed_before_receipt:
            raise ValueError("This order was already billed before the goods arrived.")
        if not po.supplier_id:
            raise ValueError("This purchase order has no supplier and cannot be billed.")
        if not lines:
            raise ValueError("Choose at least one line to bill.")
        locked = {i.id: i for i in PurchaseOrderItem.objects.select_for_update().filter(purchase_order=po)}
        po = PurchaseOrder.objects.select_for_update().get(pk=po.pk)
        items_data, cleared_by_item, qty_by_item = [], {}, {}
        for row in lines:
            it = locked.get(row["po_item_id"]) or next((v for k, v in locked.items() if str(k) == str(row["po_item_id"])), None)
            if it is None:
                raise ValueError("One of the lines is not on this purchase order.")
            qty = Decimal(str(row["quantity"]))
            already = qty_by_item.get(it.id, Decimal("0"))
            if qty <= 0:
                raise ValueError("Quantities must be more than zero.")
            if qty + already > it.quantity_not_invoiced:
                raise ValueError(
                    "Cannot bill %s of %s: only %s received and not yet invoiced." % (qty, it.product.name, it.quantity_not_invoiced))
            qty_by_item[it.id] = already + qty
            g = grni_value_for(po, it, qty)
            cleared_by_item.setdefault(it.id, Decimal("0"))
            cleared_by_item[it.id] += g
            if row.get("unit_cost") is not None:
                unit_cost = Decimal(str(row["unit_cost"]))
                line_total = q2(qty * unit_cost)
            else:
                unit_cost = (g / qty).quantize(Decimal("0.0001"))
                line_total = g      # exact, so a bill that matches the order has no price difference
            vat = row.get("vat_amount")
            if vat is None:
                net = q2(PurchaseService._line_net(it, qty))
                vat = q2(net * Decimal(str(it.tax_rate or 0)) / Decimal("100"))
            typed_vat = row.get("vat_amount") is not None
            entry = {
                "vat_typed": typed_vat, "vat_excess_reason": row.get("vat_excess_reason", ""),
                "description": "%s (received on %s)" % (it.product.name, po.po_number),
                "quantity": qty, "unit_cost": unit_cost, "line_total": line_total,
                "vat_amount": q2(vat), "po_item_id": it.id, "po_quantity": qty,
                "grni_cleared": g,
            }
            if "vat_claimable" in row:
                entry["vat_claimable"] = row["vat_claimable"]
            if row.get("vat_reason"):
                entry["vat_reason"] = row["vat_reason"]
            items_data.append(entry)
        # When this invoice finishes billing everything that was received, clear the last kobo so
        # GRNI for the order ends at exactly zero.
        all_billed = all(
            (i.quantity_received - i.quantity_billed - qty_by_item.get(i.id, Decimal("0"))) <= 0
            for i in locked.values() if i.quantity_received > 0)
        outstanding = Decimal(str(po.grni_value_received)) - Decimal(str(po.grni_value_billed))
        planned = sum((e["grni_cleared"] for e in items_data), Decimal("0"))
        if all_billed:
            items_data[-1]["grni_cleared"] += outstanding - planned
        elif planned > outstanding:
            raise ValueError("This invoice is for more than the goods received and not yet invoiced.")

        bill = BillService.create_bill(
            {"supplier": po.supplier, "issue_date": issue_date, "due_date": due_date, "reference": reference or "",
             "tax_amount": Decimal("0"), "notes": notes or "Supplier invoice for goods received on %s" % po.po_number,
             "status": Bill.RECEIVED, "source_purchase_order": po},
            items_data, po.organisation, user, strict_gl=True)
        total_cleared = Decimal("0")
        for e in items_data:
            it = locked[e["po_item_id"]]
            it.quantity_billed = it.quantity_billed + e["po_quantity"]
            it.save(update_fields=["quantity_billed", "updated_at"])
            total_cleared += e["grni_cleared"]
        po.grni_value_billed = Decimal(str(po.grni_value_billed)) + total_cleared
        po.save(update_fields=["grni_value_billed", "updated_at"])
        return bill


class PurchaseReturnService:
    """Process returns of received goods to a supplier."""

    @staticmethod
    @transaction.atomic
    def process_return(organisation, purchase_order, items, return_date=None,
                       refund_method="ap", reason="", created_by=None):
        """Create a PurchaseReturn, reduce inventory, and post the reversing journal.

        items: [{product_id, quantity, unit_cost?}]  (unit_cost defaults to the PO line cost)

        Goods the supplier has already INVOICED (billed):
            DR Accounts Payable / Cash / Bank (total incl VAT)
            CR Inventory (net cost)   CR Input VAT (the share that was claimable)
            CR Inventory/expense (the share of VAT that was added to cost when the bill was booked)
        Goods received but NOT yet invoiced (still in Goods Received Not Invoiced):
            DR GRNI   CR Inventory     (no VAT: none was ever booked)
        """
        from datetime import date as _date
        from apps.accounting.exceptions import GLAccountNotConfigured
        from apps.accounting.foundation_accounts import grni_account
        from apps.accounting.services import AccountingService, AccountMappingService, safe_post_gl
        from apps.inventory.models import Product
        from apps.tax import input_vat
        from .models import PurchaseReturn, PurchaseReturnItem, PurchaseOrderItem

        return_date = AccountingService._coerce_date(return_date) if return_date else _date.today()
        if not items:
            raise ValueError("A purchase return must have at least one line.")

        # PO VAT rate (proportional) for reversing input VAT.
        subtotal = Decimal(str(purchase_order.subtotal or 0))
        vat_rate = (Decimal(str(purchase_order.tax_amount or 0)) / subtotal) if subtotal else Decimal("0")

        pret = PurchaseReturn.objects.create(
            organisation=organisation,
            purchase_order=purchase_order,
            supplier=purchase_order.supplier,
            warehouse=purchase_order.warehouse,
            return_number=PurchaseReturn.generate_number(organisation),
            return_date=return_date,
            reason=reason,
            refund_method=refund_method,
            created_by=created_by,
        )

        net_total = Decimal("0")          # billed goods (what the supplier invoiced)
        physical_net = Decimal("0")
        service_net = Decimal("0")
        grni_net = Decimal("0")           # received but not yet invoiced
        grni_net_total_qty_value = Decimal("0")
        for row in items:
            product = Product.objects.get(id=row["product_id"], organisation=organisation)
            qty = Decimal(str(row["quantity"]))
            if qty <= 0:
                continue
            po_item = PurchaseOrderItem.objects.select_for_update().filter(
                purchase_order=purchase_order, product=product
            ).first()
            unit_cost = Decimal(str(row.get("unit_cost") or (po_item.unit_cost if po_item else 0)))
            line_total = qty * unit_cost

            # How much of this return is goods the supplier has NOT invoiced yet.
            q_grni = Decimal("0")
            if po_item is not None and not purchase_order.billed_before_receipt:
                q_grni = min(qty, max(Decimal(str(po_item.quantity_received)) - Decimal(str(po_item.quantity_billed)), Decimal("0")))
            q_billed = qty - q_grni
            if q_grni > 0:
                grni_part = grni_value_for(purchase_order, po_item, q_grni)
                grni_net += grni_part
            billed_value = unit_cost * q_billed
            net_total += billed_value

            PurchaseReturnItem.objects.create(
                organisation=organisation, purchase_return=pret, po_item=po_item,
                product=product, quantity_returned=qty, unit_cost=unit_cost, line_total=line_total,
            )
            # Reduce stock (goods leave our warehouse back to the supplier).
            if product.product_type == "physical":
                InventoryService.record_movement(
                    organisation=organisation, product=product, warehouse=purchase_order.warehouse,
                    quantity=-qty, movement_type="adjustment_out", unit_cost=unit_cost,
                    reference=pret.return_number, created_by=created_by,
                )
                physical_net += billed_value
            else:
                service_net += billed_value
            # Roll back the received quantity on the PO line (and the billed quantity for the billed part).
            if po_item:
                po_item.quantity_received = max(Decimal("0"), po_item.quantity_received - qty)
                fields = ["quantity_received"]
                if q_billed > 0 and not purchase_order.billed_before_receipt:
                    po_item.quantity_billed = max(Decimal("0"), po_item.quantity_billed - q_billed)
                    fields.append("quantity_billed")
                po_item.save(update_fields=fields)
        if grni_net > 0:
            purchase_order.grni_value_received = max(
                Decimal("0"), Decimal(str(purchase_order.grni_value_received)) - grni_net)
            purchase_order.save(update_fields=["grni_value_received", "updated_at"])

        vat_total = (net_total * vat_rate).quantize(Decimal("0.01"))
        grand_total = net_total + vat_total
        pret.subtotal = net_total + grni_net
        pret.tax_amount = vat_total
        pret.total_amount = grand_total + grni_net
        pret.save(update_fields=["subtotal", "tax_amount", "total_amount"])

        # How the bills for these goods booked their VAT: reverse it the same way.
        ratio = input_vat.po_claim_ratio(organisation, purchase_order)
        vat_claimable = (vat_total * ratio).quantize(Decimal("0.01"))
        vat_to_cost = vat_total - vat_claimable

        def _post():
            zero = Decimal("0")
            if refund_method == "cash":
                debit_acct = AccountMappingService.resolve(organisation, "cash_account")
            elif refund_method == "bank":
                debit_acct = AccountMappingService.resolve(organisation, "bank_account")
            else:
                debit_acct = AccountingService._resolve_party_account(
                    organisation, purchase_order.supplier, 'payable_account', 'accounts_payable', '2001')
            lines = []
            if grand_total > 0:
                lines.append((debit_acct, grand_total, zero))   # DR AP / Cash / Bank
            if grni_net > 0:
                lines.append((grni_account(organisation), grni_net, zero))   # DR GRNI (never invoiced, no VAT)
            # Stocked lines reverse Inventory; service/non-stocked lines reverse the
            # expense account they were originally booked to (post_bill_approved_journal
            # debits general_expense_account for non-capitalised, non-stocked lines) —
            # previously this always credited Inventory regardless of item type.
            inventory_credit = physical_net + grni_net + (vat_to_cost if physical_net > 0 or service_net <= 0 else zero)
            expense_credit = service_net + (vat_to_cost if not (physical_net > 0 or service_net <= 0) else zero)
            if inventory_credit > 0:
                inv_acct = AccountMappingService.resolve(organisation, "inventory_account")
                lines.append((inv_acct, zero, inventory_credit))  # CR Inventory
            if expense_credit > 0:
                expense_acct = AccountMappingService.resolve(organisation, "general_expense_account")
                lines.append((expense_acct, zero, expense_credit))  # CR Purchases/Service expense
            if vat_claimable > 0:
                vat_acct = AccountMappingService.resolve(organisation, "vat_input_account")
                lines.append((vat_acct, zero, vat_claimable))  # CR VAT Input (reverse recoverable)
            AccountingService.post_journal_entry(
                organisation, f"Purchase return {pret.return_number}", return_date,
                lines, created_by, ref=pret.return_number,
                source_type="purchase_return", source_ref=str(pret.id),
            )

        safe_post_gl(_post, model_instance=pret)
        return pret
