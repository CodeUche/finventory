"""
The deny-by-default list of everything a phone pass may call.

Anything not in ALLOWLIST is refused for phone passes (403), before the view runs and whatever
permission classes the view declares. Entries are matched on the EXACT view class (full dotted
path) and the action name (ViewSet) or HTTP method (plain APIView). A subclass in another module
does not match.

Each entry says:
  level        "any"  = phone account endpoints (own views, no business needed)
               "view" = readable at View and Full
               "full" = Full only
  methods      the HTTP methods the entry covers (HEAD rides with GET)
  needs_key    a create: the Idempotency-Key header is mandatory (400 without it)
  output       fields the phone may receive (see renderers.py). Fail closed: nothing else leaves.
               PASS_THROUGH is a deliberate, named marker for report views (aggregate totals only)
               and for the phone's own account endpoints, which build safe output themselves.
  input_fields for writes: the only body keys a phone may send (anything else is a 400)
  fk_inputs    for writes: body key -> "app_label.Model"; checked to belong to THIS business by
               an explicit organisation filter (not left to the database policy)
  flag         the entry exists only while this setting is true (a held feature)
  rule         name of an extra phone-only rule in authentication.py

Held, not on the list (server_design.md 5.3): invoice create and payment, every edit, every
delete, void and cancel, stock adjustments, expense create (behind its switch), customer
statement, store credit, stock availability, stock reasons, exports, AI chat, everything else.
"""

from dataclasses import dataclass, field

PASS_THROUGH = "__pass_through__"


@dataclass(frozen=True)
class Entry:
    level: str
    methods: frozenset
    needs_org: bool = True
    needs_key: bool = False
    output: object = None
    input_fields: frozenset | None = None
    fk_inputs: dict = field(default_factory=dict)
    flag: str | None = None
    rule: str | None = None


GET = frozenset({"GET"})
POST = frozenset({"POST"})
DELETE = frozenset({"DELETE"})

# ── output whitelists ─────────────────────────────────────────────────────────
# A tuple keeps those keys of each record (values as they come). A dict maps a key to None
# (keep as is) or to a nested spec for a list of records or one nested record.

_INVOICE_ITEM = ("id", "product", "product_name", "product_sku", "quantity", "quantity_returned",
                 "unit_price", "discount_percent", "tax_rate", "tax_amount", "line_total")
_INVOICE_PAYMENT = ("id", "amount", "method", "reference", "received_at")
OUT_INVOICE = {
    **{k: None for k in (
        "id", "invoice_number", "customer", "customer_name", "status", "payment_method",
        "issue_date", "due_date", "location", "location_name", "subtotal", "discount_amount",
        "tax_amount", "shipping_amount", "shipping_tax_amount", "adjustment_amount",
        "total_amount", "delivery_charge", "credit_applied", "amount_paid", "amount_due",
        "notes", "created_at", "refund_status", "returns_amount", "firs_status", "firs_irn",
    )},
    "items": _INVOICE_ITEM,
    "payments": _INVOICE_PAYMENT,
}
OUT_SALE_RETURN = {
    **{k: None for k in (
        "id", "return_number", "invoice", "invoice_number", "customer_name", "reason",
        "return_date", "total_refund", "restocked", "created_at",
    )},
    "items": ("id", "product", "product_name", "product_sku", "quantity_returned",
              "unit_price", "refund_amount"),
}
OUT_LOCATION = ("id", "name", "is_active")
OUT_CUSTOMER = (
    "id", "code", "name", "customer_type", "email", "phone", "address", "credit_limit",
    "payment_terms_days", "outstanding_balance", "store_credit", "available_credit",
    "is_credit_blocked", "is_active", "created_at", "updated_at",
)
OUT_PRODUCT = (
    "id", "sku", "name", "description", "category", "category_name", "brand", "unit_of_measure",
    "product_type", "cost_price", "selling_price", "wholesale_price", "reorder_level", "barcode",
    "is_active", "is_taxable", "vat_rate", "image", "total_stock", "quantity_incoming",
    "created_at", "updated_at",
)
OUT_STOCK_ITEM = (
    "id", "product", "product_name", "product_sku", "warehouse", "warehouse_name",
    "quantity_on_hand", "quantity_available", "quantity_incoming", "incoming_eta",
    "is_low_stock", "stock_level",
)
OUT_CATEGORY = ("id", "name", "parent")
OUT_WAREHOUSE = ("id", "name", "is_active", "is_default")
OUT_EXPENSE = (
    "id", "category", "category_name", "amount", "is_income", "description", "expense_date",
    "payment_method", "reference", "attachment", "is_approved", "recorded_by_name", "created_at",
)
OUT_EXPENSE_CATEGORY = ("id", "name", "is_income")
OUT_NOTIFICATION = ("id", "category", "title", "body", "link", "is_read", "created_at")

# ── input whitelists for creates ──────────────────────────────────────────────

IN_CUSTOMER = frozenset({
    "name", "customer_type", "email", "phone", "address", "contact_person",
    "payment_terms_days", "notes", "is_active", "code",
})
IN_PRODUCT = frozenset({
    "sku", "name", "description", "unit_of_measure", "selling_price", "cost_price",
    "reorder_level", "barcode", "is_active", "is_taxable", "category",
})
IN_EXPENSE = frozenset({
    "amount", "description", "expense_date", "payment_method", "category_label", "reference",
    "attachment",
})

# Notification categories a phone never sees (payroll and HR are never on phones in v1).
NOTIFICATION_EXCLUDED_CATEGORIES = ("payroll", "leave")


def _read(path, action, output, *, methods=GET):
    return (path, action), Entry(level="view", methods=methods, output=output)


def _mine(path, action, methods):
    return (path, action), Entry(level="any", methods=methods, needs_org=False, output=PASS_THROUGH)


_S = "apps.sales.views."
_C = "apps.customers.views."
_I = "apps.inventory.views."
_E = "apps.expenses.views."
_R = "apps.reports.views."
_N = "apps.notifications.views."
_M = "apps.mobile.views."

ALLOWLIST: dict = dict([
    # ── phone account endpoints (no business needed) ──
    _mine(_M + "LogoutView", "post", POST),
    _mine(_M + "MeView", "get", GET),
    _mine(_M + "SessionListView", "get", GET),
    _mine(_M + "SessionDetailView", "delete", DELETE),
    _mine(_M + "SessionRevokeAllView", "post", POST),

    # ── reads (View and Full) ──
    _read(_S + "InvoiceViewSet", "list", OUT_INVOICE),
    _read(_S + "InvoiceViewSet", "retrieve", OUT_INVOICE),
    _read(_S + "SaleReturnViewSet", "list", OUT_SALE_RETURN),
    _read(_S + "SaleReturnViewSet", "retrieve", OUT_SALE_RETURN),
    _read(_S + "LocationViewSet", "list", OUT_LOCATION),
    _read(_C + "CustomerViewSet", "list", OUT_CUSTOMER),
    _read(_C + "CustomerViewSet", "retrieve", OUT_CUSTOMER),
    _read(_I + "ProductViewSet", "list", OUT_PRODUCT),
    _read(_I + "ProductViewSet", "retrieve", OUT_PRODUCT),
    _read(_I + "ProductViewSet", "low_stock", OUT_STOCK_ITEM),
    _read(_I + "StockItemViewSet", "list", OUT_STOCK_ITEM),
    _read(_I + "StockItemViewSet", "retrieve", OUT_STOCK_ITEM),
    _read(_I + "CategoryViewSet", "list", OUT_CATEGORY),
    _read(_I + "WarehouseViewSet", "list", OUT_WAREHOUSE),
    _read(_E + "ExpenseViewSet", "list", OUT_EXPENSE),
    _read(_E + "ExpenseViewSet", "retrieve", OUT_EXPENSE),
    _read(_E + "ExpenseCategoryViewSet", "list", OUT_EXPENSE_CATEGORY),
    # reports: aggregate totals only (no personal records), so the whole reply is allowed
    *[_read(_R + name, "get", PASS_THROUGH) for name in (
        "SalesSummaryView", "TopProductsView", "TopCustomersView", "ProfitAndLossView",
        "ExpenseBreakdownView", "InventoryValuationView", "CashFlowView", "ARAgingView",
        "APAgingView", "VATSummaryView", "SalesByCustomerView", "SalesByProductView",
    )],
    # the bell (payroll and leave are filtered out in the view)
    _read(_N + "NotificationViewSet", "list", OUT_NOTIFICATION),
    _read(_N + "NotificationViewSet", "retrieve", OUT_NOTIFICATION),
    _read(_N + "NotificationViewSet", "unread_count", ("count",)),
    # the one write allowed at View: it only changes the person's own read flags
    _read(_N + "NotificationViewSet", "mark_read", OUT_NOTIFICATION, methods=POST),
    _read(_N + "NotificationViewSet", "mark_all_read", ("marked",), methods=POST),

    # ── writes (Full only, Idempotency-Key mandatory) ──
    ((_C + "CustomerViewSet", "create"), Entry(
        level="full", methods=POST, needs_key=True, output=OUT_CUSTOMER, input_fields=IN_CUSTOMER)),
    ((_I + "ProductViewSet", "create"), Entry(
        level="full", methods=POST, needs_key=True, output=OUT_PRODUCT, input_fields=IN_PRODUCT,
        fk_inputs={"category": "inventory.Category"})),
    ((_E + "ExpenseViewSet", "create"), Entry(
        level="full", methods=POST, needs_key=True, output=OUT_EXPENSE, input_fields=IN_EXPENSE,
        flag="MOBILE_ALLOW_EXPENSE_CREATE", rule="expense_create")),
])


def validate_allowlist() -> list[str]:
    """Problems with the list itself (empty means fine). Used by a test and at start-up checks:
    every entry must name a real view class and a real action, and carry an output rule."""
    import importlib

    problems = []
    for (path, action), entry in ALLOWLIST.items():
        module_path, _, cls_name = path.rpartition(".")
        try:
            cls = getattr(importlib.import_module(module_path), cls_name)
        except Exception as exc:
            problems.append(f"{path}: cannot import ({exc})")
            continue
        if not hasattr(cls, action):
            problems.append(f"{path}: no action or method named {action!r}")
        if entry.output is None:
            problems.append(f"{path}.{action}: no output rule (use a whitelist or PASS_THROUGH)")
        if entry.level == "full" and not entry.input_fields:
            problems.append(f"{path}.{action}: a write needs an input whitelist")
        if entry.output is PASS_THROUGH or entry.output == PASS_THROUGH:
            ok = path.startswith(_R) or path.startswith(_M)
            if not ok:
                problems.append(f"{path}.{action}: PASS_THROUGH is only for reports and phone account views")
    return problems
