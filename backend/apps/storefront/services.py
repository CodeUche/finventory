"""
Storefront ordering.

An order from the public internet is untrusted input that ends in the ledger,
so the rules are strict: the organisation comes from the slug, the catalogue is
re-read server-side, and money is recomputed from our own prices.
"""

from __future__ import annotations

import logging
import secrets
from decimal import Decimal

from django.db import connection, transaction
from django.db.models import Sum

from apps.core.middleware import _set_org
from apps.core.utils import round_money
from apps.sales.services import SaleService

from .models import Storefront, StorefrontOrder, StorefrontOrderItem

logger = logging.getLogger(__name__)
ZERO = Decimal("0")

# No I, O, 0 or 1 — a customer reads this out over the phone.
_REF_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class StorefrontError(Exception):
    """A problem the customer should see, phrased for them."""


class StorefrontBadInput(StorefrontError):
    """The cart itself is not something we can price (a 400, not a 422)."""


class StorefrontService:
    @staticmethod
    def resolve(slug: str) -> Storefront:
        """The only way a public request picks a tenant.

        Also binds the database connection to that tenant, so every query that
        follows is held to it by row-level security. RLSMiddleware clears the
        binding when the request ends; a caller outside a request must clear it
        itself.
        """
        slug = (slug or "").lower()
        org_id = StorefrontService._published_org_id(slug)
        if org_id is None:
            raise StorefrontError("This shop is not available.")
        _set_org(str(org_id))
        shop = (
            Storefront.objects
            .select_related("organisation")
            .filter(organisation_id=org_id, slug=slug, is_published=True)
            .first()
        )
        if shop is None:
            raise StorefrontError("This shop is not available.")
        return shop

    @staticmethod
    def _published_org_id(slug: str):
        """Which organisation owns this published slug, or None.

        On PostgreSQL there is no tenant yet, so row-level security would hide
        the row; the SECURITY DEFINER function from migration 0005 returns just
        the organisation id.
        """
        if connection.vendor != "postgresql":
            return (
                Storefront.objects.filter(slug=slug, is_published=True)
                .values_list("organisation_id", flat=True).first()
            )
        with connection.cursor() as cursor:
            cursor.execute("SELECT public.storefront_published_org_id(%s)", [slug])
            return cursor.fetchone()[0]

    @staticmethod
    def published_products(shop: Storefront):
        """Published, active products with a stock flag attached.

        Annotates availability rather than exposing quantities — a customer
        needs to know whether they can buy it, not how much the shop holds.
        """
        from apps.inventory.models import Product, StockItem

        products = (
            Product.objects
            .filter(organisation=shop.organisation, is_active=True, is_published=True)
            .select_related("category", "organisation", "tax_class")
            .order_by("name")
        )
        stock = {
            row["product_id"]: row["qty"] or ZERO
            for row in StockItem.objects
            .filter(organisation=shop.organisation)
            .values("product_id").annotate(qty=Sum("quantity_on_hand"))
        }
        out = []
        for product in products:
            available = stock.get(product.id, ZERO)
            # A service has nothing to count, so it is always orderable.
            if getattr(product, "product_type", "physical") != "physical":
                available = Decimal("1")
            product._available = available
            if shop.hide_out_of_stock and available <= 0:
                continue
            out.append(product)
        return out

    @staticmethod
    def _reference() -> str:
        for _ in range(10):
            ref = "".join(secrets.choice(_REF_ALPHABET) for _ in range(8))
            if not StorefrontOrder.objects.filter(reference=ref).exists():
                return ref
        raise StorefrontError("Could not start your order. Please try again.")

    @staticmethod
    @transaction.atomic
    def place_order(shop: Storefront, data: dict) -> StorefrontOrder:
        """Turn a validated public payload into an order.

        Prices come from our catalogue, never from the request — otherwise
        anyone could post their own price and we would honour it.
        """
        from apps.inventory.models import Product

        if not shop.accepts_orders:
            raise StorefrontError("This shop is not taking orders right now.")

        products = StorefrontService._load_products(shop, data)
        fulfilment_wanted = data.get("fulfilment", StorefrontOrder.Fulfilment.PICKUP)

        table = None
        if data.get("table_code"):
            from apps.pos.models import RestaurantTable
            table = RestaurantTable.objects.filter(
                organisation=shop.organisation, name__iexact=data["table_code"].strip(),
                is_active=True,
            ).first()
            if table is None:
                raise StorefrontError("That table code is not recognised.")
        fulfilment = StorefrontOrder.Fulfilment.TABLE if table else fulfilment_wanted

        # The figures come from ONE function shared with quote(), so they cannot drift apart.
        priced = StorefrontService._price_cart(shop, data["items"], products, fulfilment)

        order = StorefrontOrder.objects.create(
            organisation=shop.organisation,
            storefront=shop,
            reference=StorefrontService._reference(),
            fulfilment=fulfilment,
            customer_name=data["customer_name"].strip(),
            customer_phone=data["customer_phone"].strip(),
            customer_email=(data.get("customer_email") or "").strip(),
            delivery_address=(data.get("delivery_address") or "").strip(),
            note=(data.get("note") or "").strip(),
            table=table,
        )
        for line in priced["lines"]:
            StorefrontOrderItem.objects.create(
                organisation=shop.organisation, order=order, product=line["product"],
                product_name=line["product"].name, quantity=line["quantity"],
                unit_price=line["unit_price"], line_total=line["line_total"],
                net_unit_price=line["net_price"], tax_rate=line["rate"], vat_amount=line["vat"],
            )

        order.subtotal = priced["subtotal"]
        order.delivery_fee = priced["delivery_fee"]
        order.delivery_vat = priced["delivery_vat"]
        order.delivery_charge = priced["delivery_charge"]
        order.total = priced["total"]
        order.save(update_fields=[
            "subtotal", "delivery_fee", "delivery_vat", "delivery_charge", "total", "updated_at"])
        return order

    @staticmethod
    def _load_products(shop: Storefront, data: dict) -> dict:
        """The published products the cart names, read from this shop's own catalogue only."""
        from apps.inventory.models import Product

        if not shop.accepts_orders:
            raise StorefrontError("This shop is not taking orders right now.")
        wanted = {line["product_id"] for line in data["items"]}
        products = {
            str(p.id): p for p in Product.objects.filter(
                organisation=shop.organisation, id__in=list(wanted), is_active=True,
                is_published=True,
            ).select_related("tax_class")
        }
        # Anything not in the published catalogue is refused outright rather
        # than silently dropped, so the customer's total is never a surprise.
        if any(pid not in products for pid in wanted):
            raise StorefrontError("Some items are no longer available. Please refresh and try again.")
        return products

    @staticmethod
    def _price_cart(shop: Storefront, items: list, products: dict, fulfilment) -> dict:
        """The money for a cart. Pure: reads, never writes. place_order() saves what this returns
        and quote() returns it, so the price check and the order are one calculation."""
        wanted = {}
        for line in items:                      # a product named twice is one line (last quantity wins, as before)
            wanted[line["product_id"]] = line["quantity"]

        subtotal = ZERO
        basis = []          # [(line value, VAT rate, price includes VAT)] for the delivery VAT, as the invoice will see it
        lines = []
        vat_included = ZERO
        for product_id, quantity in wanted.items():
            product = products[product_id]
            net_price = Decimal(str(product.selling_price or 0))
            rate = SaleService.default_tax_rate(product)
            line_net = round_money(Decimal(str(quantity)) * net_price)
            if net_price > 0 and line_net <= 0:
                raise StorefrontBadInput("That quantity is too small to price. Please order a little more.")
            # What the customer pays, VAT included, worked out by the SAME
            # function the invoice uses, so the shop and the invoice cannot
            # disagree (NTA 2025 values the price paid as including the VAT).
            vat, line_total = SaleService.apply_tax(product, line_net, rate)
            lines.append({
                "product": product, "quantity": quantity, "net_price": net_price, "rate": rate,
                "vat": vat, "line_total": line_total,
                "unit_price": round_money(line_total / Decimal(str(quantity)), 4) if quantity else line_total,
            })
            subtotal += line_total
            vat_included += vat
            basis.append((line_net, rate, product.tax_type == "inclusive"))

        if shop.minimum_order and subtotal < Decimal(str(shop.minimum_order)):
            raise StorefrontError(
                f"Orders start at {shop.minimum_order}. Please add a little more."
            )

        # Delivery fee: a flat charge, waived once the free-delivery threshold
        # is met (if the merchant set one). Never applies to pickup or table
        # service — only an actual delivery has anything to charge for.
        # fulfilment already accounts for a table code overriding the
        # requested fulfilment (see above).
        delivery_fee = ZERO
        if fulfilment == StorefrontOrder.Fulfilment.DELIVERY and shop.fixed_delivery_charge:
            charge = Decimal(str(shop.fixed_delivery_charge))
            threshold = shop.free_delivery_threshold
            if threshold is None or subtotal < Decimal(str(threshold)):
                delivery_fee = charge

        # VAT on the delivery fee follows the goods (apps.sales.delivery_vat), worked out from
        # the same line values the invoice will use, so the order, the quote the page showed
        # and the invoice raised from it carry one figure.
        # The fee is priced like the goods: with VAT-inclusive prices its VAT is inside it, so the customer
        # pays the fee as set. delivery_fee is always the ex-VAT part.
        delivery_charge = delivery_fee
        delivery_vat, inside = StorefrontService._delivery_vat(delivery_charge, basis)
        delivery_fee = delivery_charge - inside

        total = subtotal + delivery_fee + delivery_vat
        return {
            "lines": lines, "subtotal": subtotal, "delivery_fee": delivery_fee,
            "delivery_vat": delivery_vat, "delivery_charge": delivery_charge,
            "delivery_vat_included": inside, "total": total, "vat_included": vat_included,
        }

    @staticmethod
    def _delivery_vat(charge, basis) -> tuple:
        """(VAT on the delivery fee, the part of it inside the fee), by the one rule, when the
        delivery-follows-goods switch is on."""
        from apps.sales import delivery_vat, rules
        if charge <= ZERO or not rules.delivery_vat_follows_goods():
            return ZERO, ZERO
        split = delivery_vat.split_delivery(charge, basis)
        return sum((vat for _, vat in split), ZERO), delivery_vat.vat_inside(basis, split)

    @staticmethod
    def delivery_fee_of(order: StorefrontOrder) -> Decimal:
        """The delivery charge (before its VAT) an order carries. Orders placed before the fee and its
        VAT were stored separately kept only total - subtotal, which was the whole fee then."""
        if order.delivery_fee or order.delivery_vat:
            return Decimal(str(order.delivery_fee))
        return max(order.total - order.subtotal, ZERO)

    @staticmethod
    def quote(shop: Storefront, data: dict) -> dict:
        """What an order would cost, worked out by the SAME function place_order() uses.

        Pure: no database writes at all (it used to place a whole order and roll it back, which
        made every price check a write on the open internet). The checkout page shows these
        figures instead of adding its own up, so the total the customer sees before ordering is
        the total of the order and of the invoice."""
        products = StorefrontService._load_products(shop, data)
        priced = StorefrontService._price_cart(
            shop, data["items"], products, data.get("fulfilment", StorefrontOrder.Fulfilment.PICKUP))
        return {k: priced[k] for k in (
            "subtotal", "delivery_fee", "delivery_vat", "delivery_vat_included", "total", "vat_included")}

    # ── Merchant side ───────────────────────────────────────────────────────
    @staticmethod
    @transaction.atomic
    def accept_order(order: StorefrontOrder, user=None) -> StorefrontOrder:
        """Accept an order: it becomes a real sale.

        A table order becomes a POS order so it reaches the kitchen; everything
        else becomes an invoice. Either way it lands in the same ledger the
        counter uses — no second accounting path.
        """
        order = StorefrontOrder.objects.select_for_update().get(pk=order.pk)
        if order.status != StorefrontOrder.Status.PLACED:
            raise StorefrontError("This order has already been dealt with.")
        if order.invoice_id or order.pos_order_id:
            raise StorefrontError("This order has already been turned into a sale.")

        if order.table_id:
            order.pos_order = StorefrontService._to_pos_order(order, user)
        else:
            order.invoice = StorefrontService._to_invoice(order, user)

        order.status = StorefrontOrder.Status.CONFIRMED
        order.save(update_fields=["status", "invoice", "pos_order", "updated_at"])
        return order

    @staticmethod
    def _lines(order: StorefrontOrder) -> list[dict]:
        """Invoice lines that reproduce exactly what the customer was shown.

        New orders copy the price and VAT rate recorded at order time. Orders
        placed before VAT-inclusive display stored the pre-VAT price as what
        the customer saw, so the invoice used to add VAT on top of it; for
        those, the VAT is taken out of the total they were shown instead.
        """
        lines = []
        for item in order.items.all():
            if not item.product_id:
                continue
            if item.tax_rate is not None:
                lines.append({
                    "product_id": str(item.product_id), "quantity": item.quantity,
                    "unit_price": item.net_unit_price, "tax_rate": item.tax_rate,
                })
                continue
            rate = SaleService.default_tax_rate(item.product)
            shown = Decimal(str(item.unit_price))
            exclusive = item.product.tax_type != "inclusive"
            net = round_money(shown / (Decimal("1") + rate / Decimal("100")), 4) if (rate > 0 and exclusive) else shown
            lines.append({
                "product_id": str(item.product_id), "quantity": item.quantity,
                "unit_price": net, "tax_rate": rate,
            })
        return lines

    @staticmethod
    def _to_invoice(order: StorefrontOrder, user=None):
        """Raised as an unpaid credit sale — the goods are promised, the money
        has not arrived. Payment then settles it through the normal path."""
        from apps.inventory.models import Warehouse
        from apps.sales.services import SaleService

        warehouse = (
            Warehouse.objects.filter(organisation=order.organisation, is_default=True).first()
            or Warehouse.objects.filter(organisation=order.organisation).first()
        )
        return SaleService.create_sale(
            organisation=order.organisation,
            created_by=user,
            customer=StorefrontService._customer_for(order),
            warehouse=warehouse,
            items=StorefrontService._lines(order),
            payment_method="credit",
            notes=f"Storefront order {order.reference}",
            sold_by="Storefront",
            # The delivery charge the customer agreed to at checkout. It was
            # left off, so the merchant's invoice silently dropped it: an order
            # shown as 3,000 + 500 delivery was invoiced with no delivery.
            # An order placed before the fee was priced like the goods keeps VAT on top of its fee.
            **({"delivery_charge": order.delivery_charge} if order.delivery_charge is not None
               else {"shipping_amount": StorefrontService.delivery_fee_of(order)}),
        )

    @staticmethod
    def _to_pos_order(order: StorefrontOrder, user=None):
        from apps.pos.services import POSOrderService
        return POSOrderService.create_order(
            organisation=order.organisation,
            created_by=user,
            order_type="dine_in",
            items=StorefrontService._lines(order),
            table_id=str(order.table_id),
            notes=f"QR order {order.reference} — {order.customer_name}",
        )

    @staticmethod
    def normalise_phone(raw: str) -> str:
        """Digits only, in Nigerian international form (234...), so "0803 111
        2222", "+234 803 111 2222" and "2348031112222" compare equal. Anything
        that is not a recognisable Nigerian mobile keeps its digits unchanged."""
        import re
        digits = re.sub(r"\D", "", raw or "")
        if digits.startswith("234") and len(digits) == 13:
            return digits
        if digits.startswith("0") and len(digits) == 11:
            return "234" + digits[1:]
        if len(digits) == 10 and digits[0] in "789":
            return "234" + digits
        return digits

    @staticmethod
    def normalise_name(raw: str) -> str:
        import re
        return re.sub(r"[^a-z0-9]+", " ", (raw or "").lower()).strip()

    @staticmethod
    def _customer_for(order: StorefrontOrder):
        """Reuse a customer only when the phone number AND the name match.

        Matching on phone alone let an anonymous buyer type someone else's
        number and have the order, as money owed, booked to that person's
        account. A duplicate customer is a small nuisance; debt on the wrong
        person is not. When the phone belongs to a different name a new
        customer is created and the merchant is told who else uses the number.
        """
        from apps.customers.models import Customer

        phone = StorefrontService.normalise_phone(order.customer_phone)
        name = StorefrontService.normalise_name(order.customer_name)
        also_used_by = ""
        if phone:
            for existing in Customer.objects.filter(
                organisation=order.organisation, phone__contains=phone[-4:],
            ):
                if StorefrontService.normalise_phone(existing.phone) != phone:
                    continue
                if StorefrontService.normalise_name(existing.name) == name:
                    return existing
                also_used_by = also_used_by or existing.name
        return Customer.objects.create(
            organisation=order.organisation,
            code=f"WEB-{order.reference}",
            name=order.customer_name or "Storefront customer",
            phone=(order.customer_phone or "").strip(),
            email=order.customer_email or "",
            address=order.delivery_address or "",
            notes=(f"Phone number also used by existing customer \"{also_used_by}\" - "
                   f"not linked automatically." if also_used_by else ""),
        )

    @staticmethod
    def set_status(order: StorefrontOrder, status: str) -> StorefrontOrder:
        valid = dict(StorefrontOrder.Status.choices)
        if status not in valid:
            raise StorefrontError("Unknown status.")
        order.status = status
        order.save(update_fields=["status", "updated_at"])
        return order
