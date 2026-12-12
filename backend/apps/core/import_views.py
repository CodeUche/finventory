"""
CSV bulk-import endpoints.

POST /api/v1/import/products/        — multipart form with `file` field (CSV)
POST /api/v1/import/customers/       — multipart form with `file` field (CSV)
POST /api/v1/import/accounts/        — multipart form with `file` field (CSV)
POST /api/v1/import/employees/       — multipart form with `file` field (CSV)
POST /api/v1/import/suggest-mapping/ — AI column-name mapper
GET  /api/v1/import/template/<entity>/ — download a CSV template

All endpoints require authentication and a valid X-Organisation-ID header.
Only managers and above can use import endpoints (IsManagerOrSuperuser).

AI column mapping uses Groq (same key as AI assistant) to intelligently map
non-standard column names (e.g. "Retail selling price") to our canonical field
names (e.g. "selling_price"). Rule-based aliases are tried first; Groq is called
only for headers that don't match any known alias.
"""

import csv
import io
import json
from decimal import Decimal, InvalidOperation

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import IsManagerOrSuperuser, IsVerified, _get_or_resolve_org
from apps.payroll.constants import STATE_CHOICES


# ---------------------------------------------------------------------------
# Column definitions per entity
# ---------------------------------------------------------------------------

# Products: all fields are optional — AI mapping + sensible defaults cover gaps.
PRODUCT_REQUIRED = []
PRODUCT_OPTIONAL = [
    "sku", "name", "selling_price", "cost_price", "wholesale_price",
    "product_type", "category", "brand", "unit_of_measure",
    "reorder_level", "barcode", "description",
    "warehouse", "opening_stock",
]
PRODUCT_ALL = PRODUCT_OPTIONAL  # kept for template generation order

CUSTOMER_REQUIRED = ["code", "name"]
# opening_balance / _date / _side let a migrating business bring its debtors
# across WITH what they already owe, instead of importing names and then
# keying every balance in by hand. Blank opening_balance = import the customer
# with no take-on at all, exactly as before these columns existed.
CUSTOMER_OPTIONAL = [
    "customer_type", "email", "phone", "address",
    "contact_person", "credit_limit", "payment_terms_days", "notes",
    "opening_balance", "opening_balance_date", "opening_balance_side",
]
CUSTOMER_ALL = CUSTOMER_REQUIRED + CUSTOMER_OPTIONAL

# Supplier: only "name" is required, matching the New Supplier form — "code" is
# optional here too (auto-generated the same way SupplierSerializer.create() does
# for the UI) rather than mandatory the way it is for customers. When "code" is
# blank the importer matches an existing supplier on its NAME, so re-running the
# same file updates that supplier instead of minting a new code and a duplicate
# record. See ImportSuppliersView below.
SUPPLIER_REQUIRED = ["name"]
SUPPLIER_OPTIONAL = [
    "code", "contact_person", "email", "phone", "address",
    "tax_id", "payment_terms_days", "notes",
    "opening_balance", "opening_balance_date", "opening_balance_side",
]
SUPPLIER_ALL = SUPPLIER_REQUIRED + SUPPLIER_OPTIONAL

ACCOUNT_REQUIRED = ["code", "name", "account_type"]
ACCOUNT_OPTIONAL = ["description"]
ACCOUNT_ALL = ACCOUNT_REQUIRED + ACCOUNT_OPTIONAL

EMPLOYEE_REQUIRED = ["first_name", "last_name", "job_title", "hire_date"]
EMPLOYEE_OPTIONAL = [
    "email", "phone", "department", "employment_type",
    "date_of_birth", "gender", "marital_status", "nin", "address",
    "next_of_kin_name", "next_of_kin_phone", "next_of_kin_relationship",
    "emergency_contact_name", "emergency_contact_phone", "grade",
    "bank_name", "bank_code", "account_number", "account_name",
    "pfa_name", "pfa_number", "pension_pin", "tin", "state_of_residence",
    "basic_salary", "housing_allowance", "transport_allowance",
    "leave_allowance", "other_allowances",
]
EMPLOYEE_ALL = EMPLOYEE_REQUIRED + EMPLOYEE_OPTIONAL

# Purchase Orders: one CSV ROW per PO LINE, not per PO — a multi-line PO
# repeats its header columns (po_number, supplier_name, ...) on every one of
# its line rows. Rows are grouped by po_number: the first row seen for a
# given po_number creates the PO header, every subsequent row with the same
# po_number adds another line to it. po_number is therefore required (not
# auto-generated) — importing is for bringing EXISTING historical PO numbers
# across from an old system, where an auto-grouping heuristic would be both
# unnecessary and unreliable.
PURCHASE_ORDER_REQUIRED = ["po_number", "supplier_name", "warehouse_name", "order_date", "product_sku", "quantity", "unit_cost"]
PURCHASE_ORDER_OPTIONAL = ["expected_date", "discount_percent", "delivery_amount", "notes"]
PURCHASE_ORDER_ALL = PURCHASE_ORDER_REQUIRED + PURCHASE_ORDER_OPTIONAL

# Budgets: same one-row-per-LINE / grouped-by-header convention as Purchase
# Orders above. A budget is identified by (budget_name, fiscal_year) — the
# first row seen for that pair creates the Budget header, every subsequent
# row with the same pair adds another BudgetLine to it. Create-only, same
# reasoning as PurchaseOrders: a Budget already has its own edit screen
# (including the monthly grid), so silently rewriting an existing budget's
# lines from a re-imported file could clobber in-progress editing.
BUDGET_REQUIRED = ["budget_name", "fiscal_year", "category_name", "category_type", "budgeted_amount"]
BUDGET_OPTIONAL = ["period_month", "sub_category", "account_code", "forecast_amount", "budget_type", "notes"]
BUDGET_ALL = BUDGET_REQUIRED + BUDGET_OPTIONAL

VALID_EMPLOYMENT_TYPES = ["full_time", "part_time", "contract"]
VALID_GENDERS = ["male", "female", ""]
VALID_MARITAL_STATUSES = ["single", "married", "divorced", "widowed", ""]
EMPLOYEE_MONEY_FIELDS = [
    "basic_salary", "housing_allowance", "transport_allowance",
    "leave_allowance", "other_allowances",
]

VALID_ACCOUNT_TYPES = [
    "asset", "liability", "equity", "revenue",
    "expense", "cost_of_goods",
]
PRODUCT_TYPES = ["physical", "service", "digital"]
UNITS = ["bottle", "carton", "case", "litre", "unit", "hour", "day", "kg", "piece"]
CUSTOMER_TYPES = [
    "retail", "wholesale", "distributor", "corporate",
    "client", "passenger", "vip", "government", "ngo",
]

CSV_ROW_LIMIT = 10_000

# Per-organisation rolling daily cap across all import endpoints — stops a
# single org from flooding the DB with repeated max-size CSV uploads.
DAILY_IMPORT_ROW_QUOTA = 50_000


def _check_import_quota(org, row_count):
    """Return (allowed, rows_used_today). Increments usage if allowed."""
    from django.core.cache import cache
    from django.utils import timezone

    key = f"import_quota:{org.id}:{timezone.now().date()}"
    used = cache.get(key, 0)
    if used + row_count > DAILY_IMPORT_ROW_QUOTA:
        return False, used
    cache.set(key, used + row_count, timeout=60 * 60 * 26)
    return True, used

# ---------------------------------------------------------------------------
# Known column aliases for rule-based matching (before calling AI)
# Format: { our_canonical_field: [list of known aliases, all lowercase] }
# ---------------------------------------------------------------------------

PRODUCT_ALIASES = {
    "sku": [
        "sku", "product code", "item code", "code", "product id", "item id",
        "stock code", "part number", "part no", "ref", "item ref", "product ref",
        "article number", "article no", "product number",
    ],
    "name": [
        "name", "product name", "item name", "product title", "title",
        "item description", "product description", "goods name", "goods",
        "description",  # inventory/stock reports often use "Description" as the product name
    ],
    "selling_price": [
        "selling_price", "selling price", "sale price", "retail price",
        "retail selling price", "price", "unit price", "mrp", "list price",
        "customer price", "vat price", "inclusive price",
    ],
    "cost_price": [
        "cost_price", "cost price", "cost", "purchase price", "buy price",
        "supply price", "supplier price", "landed cost", "net price",
    ],
    "wholesale_price": [
        "wholesale_price", "wholesale price", "wholesale selling price",
        "whole sale price", "whole sale selling price",  # common spelling variants
        "trade price", "bulk price", "distributor price", "dealer price",
    ],
    "product_type": ["product_type", "product type", "type", "item type", "goods type"],
    "category": [
        "category", "product category", "category name", "dept", "department",
        "item category", "group", "product group",
    ],
    "brand": ["brand", "brand name", "manufacturer", "make", "supplier brand"],
    "unit_of_measure": [
        "unit_of_measure", "unit", "uom", "unit of measure", "measure",
        "unit of sale", "sales unit", "unit of ms.", "unit of ms", "unit ms",
    ],
    "reorder_level": [
        "reorder_level", "reorder level", "reorder point", "minimum stock",
        "min stock", "low stock threshold", "reorder qty",
    ],
    "barcode": ["barcode", "bar code", "upc", "ean", "gtin", "isbn", "scan code"],
    "description": [
        "description", "details", "notes", "remarks", "product details",
        "item notes", "long description",
    ],
    "warehouse": [
        "warehouse", "warehouse name", "location", "store", "storage",
        "stock location", "bin", "depot",
    ],
    "opening_stock": [
        "opening_stock", "opening stock", "initial stock", "quantity",
        "qty", "stock quantity", "on hand", "stock on hand", "stock level",
        "current stock", "available qty",
    ],
}


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def _parse_csv(file_obj):
    """
    Parse CSV with smart header detection.

    Handles exported spreadsheets that have title rows, blank rows, or store/section
    headers before the actual column headers (e.g. stock availability reports).

    Returns (headers_lower, rows):
      - headers_lower: deduplicated, lowercased, non-empty column names
      - rows: list of dicts keyed by those headers
    """
    raw = file_obj.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Excel's plain "CSV (Comma delimited)" on Windows writes Windows-1252,
        # so "Café" arrived as a raw codec error ("'utf-8' codec can't decode
        # byte 0xe9…"). Fall back to it before giving up.
        try:
            text = raw.decode("cp1252")
        except UnicodeDecodeError:
            text = None
    if text is None or "\x00" in text:
        raise ValueError(
            "This file isn't a readable CSV. In Excel use File → Save As → "
            "'CSV UTF-8 (Comma delimited)', then upload that file."
        )
    raw_reader = csv.reader(io.StringIO(text))
    all_rows = [row for row in raw_reader]

    if not all_rows:
        raise ValueError("CSV file is empty")

    # Find the actual header row: first row that has 3 or more non-empty cells.
    # This skips blank rows, single-cell title rows ("STOCK AVAILABILITY REPORT"),
    # and single-cell store/section rows ("Store: DREAM WINE STORE").
    header_idx = 0
    for i, row in enumerate(all_rows):
        if sum(1 for c in row if c.strip()) >= 3:
            header_idx = i
            break

    raw_headers = all_rows[header_idx]

    # Build column index: position → lowercase header, skipping blanks and duplicates
    col_map: dict[int, str] = {}
    seen: set[str] = set()
    for j, h in enumerate(raw_headers):
        h_clean = h.strip().lower()
        if h_clean and h_clean not in seen:
            col_map[j] = h_clean
            seen.add(h_clean)

    headers_lower = list(col_map.values())
    max_col = max(col_map.keys(), default=0)

    # Build row dicts; skip rows with fewer than 2 non-empty cells (blank lines,
    # section headers like "Store: X", serial-number-only rows, etc.)
    rows: list[dict] = []
    for raw_row in all_rows[header_idx + 1:]:
        if sum(1 for c in raw_row if c.strip()) < 2:
            continue
        padded = raw_row + [""] * max(0, max_col + 1 - len(raw_row))
        row_dict = {col_map[j]: padded[j].strip() for j in col_map}
        rows.append(row_dict)

    if len(rows) > CSV_ROW_LIMIT:
        raise ValueError(
            f"CSV exceeds the {CSV_ROW_LIMIT:,}-row limit ({len(rows):,} rows found). "
            "Split the file into smaller batches and re-import."
        )

    return headers_lower, rows


def _find_live_first(model, **lookup):
    """
    Return the live record matching `lookup`, else a soft-deleted one, else None.

    The unique constraints on Warehouse (organisation, name), Product
    (organisation, sku) and Supplier (organisation, code) only cover live rows
    (condition is_deleted=False), so a live record and a deleted record can
    share one identity. The live record must always win: reviving a deleted
    twin while a live one exists would put two live rows on one identity and
    break the constraint.

    Falling back to a deleted record is a deliberate policy, not a technical
    need: re-importing an identity revives what was deleted, with its history,
    instead of starting a second record beside it.
    """
    return (
        model.objects.filter(**lookup).first()
        or model.all_objects.filter(**lookup).first()
    )


def _revive_warehouse(wh):
    """
    Bring a soft-deleted warehouse back, without letting it take over the default.

    Warehouse.save() makes a warehouse that is flagged is_default the only
    default and demotes the current one. A deleted former default would
    therefore silently steal the flag on revival, and POS and storefront sales
    would start deducting stock from it. If another live warehouse already is
    the default, the revived one comes back as an ordinary warehouse.
    """
    wh.is_deleted = False
    wh.deleted_at = None
    wh.is_active = True
    if wh.is_default and type(wh).objects.filter(
        organisation=wh.organisation, is_default=True,
    ).exclude(pk=wh.pk).exists():
        wh.is_default = False
    wh.save()


def _money(val, field, errors, row_num):
    """Parse a money string; append to errors on failure."""
    try:
        return Decimal(str(val).replace(",", ""))
    except InvalidOperation:
        errors.append({"row": row_num, "field": field, "message": f"Invalid number '{val}'"})
        return None


def _int_val(val, field, errors, row_num, default=0):
    try:
        return int(val) if val else default
    except (ValueError, TypeError):
        errors.append({"row": row_num, "field": field, "message": f"Invalid integer '{val}'"})
        return None


def _missing_required(row, required, errors, row_num):
    for col in required:
        if not row.get(col):
            errors.append({"row": row_num, "field": col, "message": "Required field is empty"})
    return any(not row.get(col) for col in required)


def _date_val(val, field, errors, row_num):
    """Parse a date string (YYYY-MM-DD, DD/MM/YYYY or MM/DD/YYYY); append to errors on failure."""
    from datetime import datetime

    val = (val or "").strip()
    if not val:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(val, fmt).date()
        except ValueError:
            continue
    errors.append({"row": row_num, "field": field, "message": f"Invalid date '{val}' — use YYYY-MM-DD"})
    return None


def _opening_balance_from_row(row, errors, row_num, default_side):
    """
    Read the opening_balance / opening_balance_date / opening_balance_side trio
    off one CSV row.

    Returns (amount, as_of_date, side), or None when the row carries no opening
    balance at all — which is the normal case and must leave the party's
    balance completely untouched.

    `side` says which way the balance runs. For a customer 'debit' means they
    owe us (the usual case); for a supplier 'credit' means we owe them. Each
    caller passes its own default so a spreadsheet that omits the column still
    does the sensible thing. A negative amount is accepted as shorthand for
    "the other way round" and flips the side, because that is how people
    actually export ledgers.
    """
    from django.utils import timezone

    raw = (row.get("opening_balance") or "").strip()
    if not raw:
        return None

    amount = _money(raw, "opening_balance", errors, row_num)
    if amount is None:
        return None

    side = (row.get("opening_balance_side") or "").strip().lower()
    if side in ("dr", "debit"):
        side = "debit"
    elif side in ("cr", "credit"):
        side = "credit"
    elif side:
        errors.append({"row": row_num, "field": "opening_balance_side",
                       "message": f"Invalid side '{side}' — use DR or CR"})
        return None
    else:
        side = default_side

    if amount < 0:
        amount = -amount
        side = "credit" if side == "debit" else "debit"

    as_of = timezone.now().date()
    if (row.get("opening_balance_date") or "").strip():
        parsed = _date_val(row["opening_balance_date"], "opening_balance_date", errors, row_num)
        if parsed is None:
            return None
        as_of = parsed

    return amount, as_of, side


def _normalize_ws(s: str) -> str:
    """Lowercase and collapse all whitespace to single spaces."""
    return " ".join(s.lower().split())


def _rule_based_mapping(csv_headers, aliases_dict):
    """
    Map CSV headers to canonical field names using the known-alias lookup.
    Normalises whitespace before comparison so 'Whole Sale  Selling Price'
    matches the alias 'whole sale selling price'.
    Returns { canonical_field: original_csv_header } for headers that matched.
    """
    # Build normalised → original mapping (first occurrence wins for duplicates)
    norm_to_original: dict[str, str] = {}
    for h in csv_headers:
        norm = _normalize_ws(h)
        if norm not in norm_to_original:
            norm_to_original[norm] = h

    mapping: dict[str, str] = {}
    used_csv_cols: set[str] = set()

    for our_field, aliases in aliases_dict.items():
        for alias in aliases:
            norm_alias = _normalize_ws(alias)
            if norm_alias in norm_to_original:
                original = norm_to_original[norm_alias]
                if original not in used_csv_cols:
                    mapping[our_field] = original
                    used_csv_cols.add(original)
                    break

    return mapping


def _groq_mapping(csv_headers, target_fields, already_mapped_csv_cols, api_key):
    """
    Call Groq to map remaining unmapped CSV headers to target fields.
    Returns { canonical_field: csv_header } for any newly found matches.
    """
    import re
    import requests as req

    unmapped_headers = [h for h in csv_headers if h not in already_mapped_csv_cols]
    unassigned_fields = [f for f in target_fields if f not in already_mapped_csv_cols.values() if f]

    if not unmapped_headers or not unassigned_fields:
        return {}

    prompt = (
        "You are a data-import assistant for a business inventory/stock management system.\n"
        f"Unmatched CSV columns: {unmapped_headers}\n"
        f"Target fields still needing a match: {unassigned_fields}\n\n"
        "Rules:\n"
        "- In stock/inventory reports, 'Description' usually means the PRODUCT NAME (map to 'name').\n"
        "- 'S/No', 'No.', 'Seq', 'Row' are serial numbers — do NOT map them to any field.\n"
        "- 'Unit of Ms.', 'UOM', 'Unit' → 'unit_of_measure'.\n"
        "- 'Qty', 'Quantity', 'Stock Qty', 'On Hand' → 'opening_stock'.\n"
        "- 'Whole Sale *' or 'Wholesale *' price columns → 'wholesale_price'.\n"
        "- 'Retail *' price columns → 'selling_price'.\n"
        "- Only map when confident. Each CSV column can only be used once.\n"
        "Return ONLY a JSON object: {\"target_field\": \"CSV Column\"}. No explanation."
    )

    try:
        resp = req.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                # llama-3.1-8b-instant was retired by Groq on 2026-08-16
                # (https://console.groq.com/docs/deprecations); gpt-oss-20b
                # is Groq's own recommended replacement for it.
                "model": "openai/gpt-oss-20b",
                "messages": [
                    {"role": "system", "content": "Return only valid JSON. No markdown, no explanation."},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0,
                "max_tokens": 300,
            },
            timeout=8,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"].strip()
        match = re.search(r'\{[^{}]*\}', content, re.DOTALL)
        if match:
            result = json.loads(match.group())
            # Validate: only keep mappings where both field and csv col are valid
            validated = {}
            used = set()
            for field, csv_col in result.items():
                if (
                    field in unassigned_fields
                    and csv_col in unmapped_headers
                    and csv_col not in used
                ):
                    validated[field] = csv_col
                    used.add(csv_col)
            return validated
    except Exception:
        pass

    return {}


def _apply_column_mapping(rows, field_to_csv_col):
    """
    field_to_csv_col: { our_canonical_field: original_csv_header }
    _parse_csv already lowercased row keys, so we normalise csv header to lowercase when looking up.
    Adds canonical field keys to each row without overwriting existing direct matches.
    """
    if not field_to_csv_col:
        return rows

    # Normalise: our_field → lowercase csv col for row lookup
    norm = {
        our_field: csv_col.strip().lower()
        for our_field, csv_col in field_to_csv_col.items()
        if csv_col
    }

    result = []
    for row in rows:
        new_row = dict(row)
        for our_field, csv_col_lower in norm.items():
            # Only add alias if: (a) our canonical key isn't already in the row,
            # or (b) it is but it's blank (prefer the remapped value)
            if csv_col_lower in row and (our_field not in row or not row[our_field]):
                new_row[our_field] = row[csv_col_lower]
        result.append(new_row)
    return result


# ---------------------------------------------------------------------------
# Products import
# ---------------------------------------------------------------------------

class ImportProductsView(APIView):
    permission_classes = [IsAuthenticated, IsVerified, IsManagerOrSuperuser]

    def post(self, request):
        import logging as _log
        import uuid as _uuid
        from decimal import Decimal as D
        from django.db import transaction
        from apps.inventory.models import Category, Product, Warehouse
        from apps.inventory.services import InventoryService

        try:
            return self._do_import(request, _uuid, D, transaction, Category, Product, Warehouse, InventoryService)
        except Exception as exc:
            _log.getLogger(__name__).exception("CSV product import failed")
            return Response({"error": f"[{type(exc).__name__}] {exc}"}, status=422)

    def _do_import(self, request, _uuid, D, transaction, Category, Product, Warehouse, InventoryService):
        org = _get_or_resolve_org(request)
        if not org:
            return Response({"error": "Organisation not found"}, status=400)

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"error": "No file uploaded"}, status=400)

        try:
            headers, rows = _parse_csv(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)

        ok, used = _check_import_quota(org, len(rows))
        if not ok:
            return Response(
                {"error": f"Daily import quota exceeded ({DAILY_IMPORT_ROW_QUOTA:,} rows/day, {used:,} already used today). Try again tomorrow."},
                status=429,
            )

        # Parse optional column mapping supplied by the frontend
        mapping_raw = request.data.get("column_mapping", "{}")
        try:
            field_to_csv_col = json.loads(mapping_raw) if isinstance(mapping_raw, str) else (mapping_raw or {})
        except Exception:
            field_to_csv_col = {}

        # Apply mapping: add canonical field keys to each row
        rows = _apply_column_mapping(rows, field_to_csv_col)

        has_warehouse_col = "warehouse" in headers or any(
            v.strip().lower() == "warehouse" or
            (v and field_to_csv_col.get("warehouse", "").strip().lower() == v.strip().lower())
            for v in field_to_csv_col.values()
        ) or "warehouse" in [r.strip().lower() for r in field_to_csv_col.values() if r]
        # Simpler: just check if any row has a warehouse value after mapping
        has_warehouse_col = any(r.get("warehouse") for r in rows[:5]) or "warehouse" in headers

        created = 0
        updated = 0
        stock_assigned = 0
        warehouses_created = 0
        errors = []
        warehouse_cache: dict = {}

        def _get_or_create_warehouse(name: str):
            """
            Return (warehouse, created_just_now).

            The second value is True only on the call that actually created the
            warehouse. A cache hit returns False, so a file with ten rows for
            one new warehouse reports one warehouse created, not ten.
            """
            key = name.strip().lower()
            if key in warehouse_cache:
                return warehouse_cache[key], False
            # A live warehouse wins; otherwise a deleted one of that name is
            # revived rather than duplicated (see _find_live_first).
            existing = _find_live_first(Warehouse, organisation=org, name__iexact=name)
            if existing is not None:
                if existing.is_deleted:
                    _revive_warehouse(existing)
                wh, wh_new = existing, False
            else:
                wh = Warehouse.objects.create(organisation=org, name=name.strip(), is_active=True)
                wh_new = True
            warehouse_cache[key] = wh
            return wh, wh_new

        for idx, row in enumerate(rows, start=2):
            row_num = idx

            # SKU: auto-generate if absent
            sku = row.get("sku", "").strip()
            if not sku:
                sku = f"AUTO-{str(_uuid.uuid4())[:8].upper()}"

            # Name: default to SKU if absent
            name = row.get("name", "").strip() or f"Product {sku}"

            # Prices: default to 0 if absent or unparseable
            selling_price_raw = row.get("selling_price", "0") or "0"
            cost_price_raw = row.get("cost_price", "0") or "0"
            wholesale_price_raw = row.get("wholesale_price", "0") or "0"

            selling_price = _money(selling_price_raw, "selling_price", errors, row_num)
            cost_price = _money(cost_price_raw, "cost_price", errors, row_num)
            wholesale_price = _money(wholesale_price_raw, "wholesale_price", errors, row_num)
            if selling_price is None:
                selling_price = D("0")
            if cost_price is None:
                cost_price = D("0")
            if wholesale_price is None:
                wholesale_price = D("0")

            product_type = row.get("product_type", "physical").lower()
            if product_type not in PRODUCT_TYPES:
                product_type = "physical"

            unit = row.get("unit_of_measure", "unit").lower()
            if unit not in UNITS:
                unit = "unit"

            reorder_level = _int_val(row.get("reorder_level", "10"), "reorder_level", errors, row_num, 10)
            if reorder_level is None:
                reorder_level = 10

            category = None
            if row.get("category"):
                category, _ = Category.objects.get_or_create(
                    organisation=org,
                    name__iexact=row["category"],
                    defaults={"name": row["category"], "organisation": org},
                )

            defaults = {
                "name": name,
                "product_type": product_type,
                "selling_price": selling_price,
                "cost_price": cost_price,
                "wholesale_price": wholesale_price,
                "brand": row.get("brand", ""),
                "unit_of_measure": unit,
                "reorder_level": reorder_level,
                "barcode": row.get("barcode", ""),
                "description": row.get("description", ""),
                "category": category,
            }
            # A live product wins; otherwise a deleted one with this SKU is
            # revived, keeping its history, rather than starting a second record
            # (see _find_live_first). The (organisation, sku) unique constraint
            # only covers live rows, so this is a policy choice, not a way round
            # a duplicate-key error.
            existing = _find_live_first(Product, organisation=org, sku=sku)
            if existing is not None:
                for _k, _v in defaults.items():
                    setattr(existing, _k, _v)
                if existing.is_deleted:
                    existing.is_deleted = False
                    existing.deleted_at = None
                existing.save()
                obj, was_created = existing, False
                updated += 1
            else:
                obj = Product.objects.create(organisation=org, sku=sku, **defaults)
                was_created = True
                created += 1

            # Warehouse + opening stock
            if product_type == "physical":
                wh_name = row.get("warehouse", "").strip()
                qty_raw = row.get("opening_stock", "").strip()
                qty = D("0")
                if qty_raw:
                    try:
                        qty = D(qty_raw.replace(",", ""))
                    except Exception:
                        errors.append({"row": row_num, "field": "opening_stock",
                                       "message": f"Invalid number '{qty_raw}'"})

                if wh_name:
                    try:
                        wh, wh_new = _get_or_create_warehouse(wh_name)
                        if wh_new:
                            warehouses_created += 1
                        if qty > 0:
                            # GL-correct take-on: Debit mapped Inventory account /
                            # Credit Take-On Suspense, scoped to this product+warehouse
                            # so re-importing the same file only posts the delta
                            # instead of doubling stock and the GL balance.
                            from apps.accounting.services import AccountingService
                            from django.utils import timezone
                            AccountingService.set_item_opening_balance(
                                org, obj, wh,
                                quantity=qty,
                                unit_cost=cost_price,
                                as_of_date=timezone.now().date(),
                                created_by=request.user,
                            )
                            stock_assigned += 1
                    except Exception as exc:
                        errors.append({"row": row_num, "field": "warehouse",
                                       "message": str(exc)})

        response_data = {
            "created": created,
            "updated": updated,
            "errors": errors,
            # Always present, so the UI can rely on the same response shape
            # everywhere. This importer updates rather than skips, so it is
            # always empty: only the create-only importers (purchase orders,
            # budgets) ever report intended skips.
            "skipped": [],
            "total_rows": len(rows),
        }
        if has_warehouse_col:
            response_data["warehouses_created"] = warehouses_created
            response_data["stock_assigned"] = stock_assigned
        return Response(response_data)


# ---------------------------------------------------------------------------
# AI Column Mapping suggestion
# ---------------------------------------------------------------------------

class SuggestColumnMappingView(APIView):
    """
    POST /api/v1/import/suggest-mapping/
    Body: { "entity": "products", "headers": ["Product Name", "Retail Price", ...] }
    Returns: { "mapping": { "name": "Product Name", "selling_price": "Retail Price" } }

    Uses rule-based alias lookup first, then Groq for any remaining headers.
    Works without GROQ_API_KEY — falls back to rules-only.
    """
    permission_classes = [IsAuthenticated, IsVerified]

    def post(self, request):
        from django.conf import settings

        org = _get_or_resolve_org(request)
        if not org:
            return Response({"error": "Organisation not found"}, status=400)

        entity = (request.data.get("entity") or "products").lower()
        headers = request.data.get("headers") or []

        if not headers:
            return Response({"mapping": {}, "method": "none"})

        if entity == "products":
            aliases = PRODUCT_ALIASES
            target_fields = PRODUCT_ALL
        else:
            # customers and accounts keep their required fields; no AI mapping needed
            return Response({"mapping": {}, "method": "none"})

        # Step 1: rule-based matching
        rule_mapping = _rule_based_mapping(headers, aliases)
        # rule_mapping: { our_field → original_csv_header }

        # Step 2: Groq for any remaining unmapped headers + unassigned fields
        used_csv_cols = set(rule_mapping.values())
        api_key = getattr(settings, "GROQ_API_KEY", "") or ""
        ai_mapping = {}
        if api_key:
            ai_mapping = _groq_mapping(headers, target_fields, used_csv_cols, api_key)

        # Merge: rule-based takes priority, AI fills gaps
        combined = {**ai_mapping, **rule_mapping}

        return Response({
            "mapping": combined,  # { our_canonical_field: original_csv_header }
            "method": "ai+rules" if ai_mapping else "rules",
        })


# ---------------------------------------------------------------------------
# Customers import
# ---------------------------------------------------------------------------

class ImportCustomersView(APIView):
    permission_classes = [IsAuthenticated, IsVerified, IsManagerOrSuperuser]

    def post(self, request):
        org = _get_or_resolve_org(request)
        if not org:
            return Response({"error": "Organisation not found"}, status=400)

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"error": "No file uploaded"}, status=400)

        try:
            headers, rows = _parse_csv(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)

        ok, used = _check_import_quota(org, len(rows))
        if not ok:
            return Response(
                {"error": f"Daily import quota exceeded ({DAILY_IMPORT_ROW_QUOTA:,} rows/day, {used:,} already used today). Try again tomorrow."},
                status=429,
            )

        missing_cols = [c for c in CUSTOMER_REQUIRED if c not in headers]
        if missing_cols:
            return Response(
                {"error": f"CSV missing required columns: {', '.join(missing_cols)}"},
                status=400,
            )

        from apps.customers.models import Customer

        created = 0
        updated = 0
        balances_set = 0
        errors = []

        for idx, row in enumerate(rows, start=2):
            row_num = idx
            if _missing_required(row, CUSTOMER_REQUIRED, errors, row_num):
                continue

            customer_type = row.get("customer_type", "retail").lower()
            if customer_type not in CUSTOMER_TYPES:
                customer_type = "retail"

            credit_limit = Decimal("0")
            if row.get("credit_limit"):
                v = _money(row["credit_limit"], "credit_limit", errors, row_num)
                if v is None:
                    continue
                credit_limit = v

            payment_terms = _int_val(row.get("payment_terms_days", "0"), "payment_terms_days", errors, row_num, 0)
            if payment_terms is None:
                payment_terms = 0

            obj, was_created = Customer.objects.update_or_create(
                organisation=org,
                code=row["code"],
                defaults={
                    "name": row["name"],
                    "customer_type": customer_type,
                    "email": row.get("email", ""),
                    "phone": row.get("phone", ""),
                    "address": row.get("address", ""),
                    "contact_person": row.get("contact_person", ""),
                    "credit_limit": credit_limit,
                    "payment_terms_days": payment_terms,
                    "notes": row.get("notes", ""),
                },
            )
            if was_created:
                created += 1
            else:
                updated += 1

            # Opening balance is posted through the SAME service the per-customer
            # "Adjust Opening Balance" action uses, so an imported take-on gets
            # identical GL treatment: Debit the customer's mapped receivable
            # account / Credit Take-On Suspense (reversed for a credit balance).
            # That service reverses this customer's own prior take-on first, so
            # re-importing a corrected file fixes the balance in place instead of
            # stacking a second entry on top of the first.
            ob = _opening_balance_from_row(row, errors, row_num, default_side="debit")
            if ob:
                amount, as_of, side = ob
                try:
                    from apps.accounting.services import AccountingService
                    AccountingService.set_customer_opening_balance(
                        org, obj, amount=amount, side=side,
                        as_of_date=as_of, created_by=request.user,
                    )
                    balances_set += 1
                except Exception as exc:
                    errors.append({"row": row_num, "field": "opening_balance",
                                   "message": f"Customer imported, but the opening balance could not be posted: {exc}"})

        return Response({
            "created": created,
            "updated": updated,
            "balances_set": balances_set,
            "errors": errors,
            "skipped": [],
            "total_rows": len(rows),
        })


# ---------------------------------------------------------------------------
# Suppliers import
# ---------------------------------------------------------------------------

class ImportSuppliersView(APIView):
    permission_classes = [IsAuthenticated, IsVerified, IsManagerOrSuperuser]

    def post(self, request):
        import uuid as _uuid

        org = _get_or_resolve_org(request)
        if not org:
            return Response({"error": "Organisation not found"}, status=400)

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"error": "No file uploaded"}, status=400)

        try:
            headers, rows = _parse_csv(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)

        ok, used = _check_import_quota(org, len(rows))
        if not ok:
            return Response(
                {"error": f"Daily import quota exceeded ({DAILY_IMPORT_ROW_QUOTA:,} rows/day, {used:,} already used today). Try again tomorrow."},
                status=429,
            )

        missing_cols = [c for c in SUPPLIER_REQUIRED if c not in headers]
        if missing_cols:
            return Response(
                {"error": f"CSV missing required columns: {', '.join(missing_cols)}"},
                status=400,
            )

        from apps.suppliers.models import Supplier

        created = 0
        updated = 0
        balances_set = 0
        errors = []

        for idx, row in enumerate(rows, start=2):
            row_num = idx
            if _missing_required(row, SUPPLIER_REQUIRED, errors, row_num):
                continue

            payment_terms = _int_val(row.get("payment_terms_days", "30"), "payment_terms_days", errors, row_num, 30)
            if payment_terms is None:
                payment_terms = 30

            name = row["name"]
            code = (row.get("code") or "").strip()

            # Find the supplier this row is about BEFORE deciding on a code.
            # A blank `code` column used to mint a fresh random code and then
            # match on it, so update_or_create() never found the supplier the
            # previous run had created: every re-import silently duplicated
            # every coded-blank supplier, with no warning at all. Match on the
            # name instead, which is the only thing such a row actually
            # identifies, and keep the code the supplier already has.
            #
            # Soft-deleted rows are included (same as the warehouse and product
            # lookups in ImportProductsView) so a deleted supplier is revived
            # on re-import instead of becoming a second copy. A LIVE row always
            # wins over a deleted one though: only live rows are covered by the
            # (organisation, code) unique constraint, and `name` is not unique
            # at all, so reviving a deleted twin while a live one exists would
            # reintroduce the very duplicate this fix removes.
            if code:
                existing = (
                    Supplier.objects.filter(organisation=org, code=code).first()
                    or Supplier.all_objects.filter(organisation=org, code=code).first()
                )
            else:
                live_matches = list(Supplier.objects.filter(organisation=org, name__iexact=name)[:2])
                if len(live_matches) > 1:
                    # `name` is not unique, so a row with no code cannot say which
                    # of several same-named suppliers it means. Guessing would
                    # overwrite the wrong one's contact details or balance.
                    errors.append({"row": row_num, "field": "code",
                                   "message": f"More than one supplier is called '{name}'. Add that supplier's code to this row so the right one is updated."})
                    continue
                existing = live_matches[0] if live_matches else Supplier.all_objects.filter(organisation=org, name__iexact=name).first()
                # A deleted supplier's code may have been taken since by a live
                # supplier with another name. Reviving it with that code would
                # break the (organisation, code) constraint, so it gets a fresh code.
                if existing is not None and existing.code and not (
                    existing.is_deleted
                    and Supplier.objects.filter(organisation=org, code=existing.code).exists()
                ):
                    code = existing.code
                else:
                    # Same auto-code scheme as SupplierSerializer.create() for the UI,
                    # so import-created and manually-created suppliers stay consistent.
                    prefix = (name[:3].upper().replace(" ", "") or "SUP").ljust(3, "X")[:3]
                    code = f"{prefix}-{_uuid.uuid4().hex[:6].upper()}"

            defaults = {
                "name": name,
                "contact_person": row.get("contact_person", ""),
                "email": row.get("email", ""),
                "phone": row.get("phone", ""),
                "address": row.get("address", ""),
                "tax_id": row.get("tax_id", ""),
                "payment_terms_days": payment_terms,
                "notes": row.get("notes", ""),
            }
            if existing is not None:
                obj = existing
                obj.code = code
                for _k, _v in defaults.items():
                    setattr(obj, _k, _v)
                if obj.is_deleted:
                    obj.is_deleted = False
                    obj.deleted_at = None
                    obj.is_active = True
                obj.save()
                updated += 1
            else:
                obj = Supplier.objects.create(organisation=org, code=code, **defaults)
                created += 1

            # Same treatment as the customer import above, mirrored for payables:
            # a supplier balance normally runs the other way (we owe them), so the
            # default side here is credit. Posts Credit the supplier's mapped
            # payable account / Debit Take-On Suspense, and re-importing corrects
            # in place rather than double-posting.
            ob = _opening_balance_from_row(row, errors, row_num, default_side="credit")
            if ob:
                amount, as_of, side = ob
                try:
                    from apps.accounting.services import AccountingService
                    AccountingService.set_supplier_opening_balance(
                        org, obj, amount=amount, side=side,
                        as_of_date=as_of, created_by=request.user,
                    )
                    balances_set += 1
                except Exception as exc:
                    errors.append({"row": row_num, "field": "opening_balance",
                                   "message": f"Supplier imported, but the opening balance could not be posted: {exc}"})

        return Response({
            "created": created,
            "updated": updated,
            "balances_set": balances_set,
            "errors": errors,
            "skipped": [],
            "total_rows": len(rows),
        })


# ---------------------------------------------------------------------------
# Chart of Accounts import
# ---------------------------------------------------------------------------

class ImportAccountsView(APIView):
    permission_classes = [IsAuthenticated, IsVerified, IsManagerOrSuperuser]

    def post(self, request):
        org = _get_or_resolve_org(request)
        if not org:
            return Response({"error": "Organisation not found"}, status=400)

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"error": "No file uploaded"}, status=400)

        try:
            headers, rows = _parse_csv(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)

        ok, used = _check_import_quota(org, len(rows))
        if not ok:
            return Response(
                {"error": f"Daily import quota exceeded ({DAILY_IMPORT_ROW_QUOTA:,} rows/day, {used:,} already used today). Try again tomorrow."},
                status=429,
            )

        missing_cols = [c for c in ACCOUNT_REQUIRED if c not in headers]
        if missing_cols:
            return Response(
                {"error": f"CSV missing required columns: {', '.join(missing_cols)}"},
                status=400,
            )

        from apps.accounting.models import Account

        created = 0
        updated = 0
        errors = []

        for idx, row in enumerate(rows, start=2):
            row_num = idx
            if _missing_required(row, ACCOUNT_REQUIRED, errors, row_num):
                continue

            account_type = row["account_type"].lower().replace(" ", "_")
            if account_type not in VALID_ACCOUNT_TYPES:
                errors.append({
                    "row": row_num,
                    "field": "account_type",
                    "message": f"Invalid account_type '{row['account_type']}'. Must be one of: {', '.join(VALID_ACCOUNT_TYPES)}",
                })
                continue

            obj, was_created = Account.objects.update_or_create(
                organisation=org,
                code=row["code"],
                defaults={
                    "name": row["name"],
                    "account_type": account_type,
                    "description": row.get("description", ""),
                },
            )
            if was_created:
                created += 1
            else:
                updated += 1

        return Response({
            "created": created,
            "updated": updated,
            "errors": errors,
            "skipped": [],
            "total_rows": len(rows),
        })


# ---------------------------------------------------------------------------
# Employee import
# ---------------------------------------------------------------------------

class ImportEmployeesView(APIView):
    """
    Bulk-create/update Employee records from a CSV file.

    Follows the same shape as ImportCustomersView/ImportAccountsView above
    (parse -> quota check -> required-column check -> per-row validate+write),
    but with a twist on the upsert key: Employee has no natural unique field
    other than the system-generated `employee_id` (assigned in Employee.save()),
    so we match existing rows by `email` (case-insensitive) when the CSV
    supplies one, and always create a new employee when it doesn't — matching
    how a bare "no email on file" employee has no reliable identity to update.

    `employee_id` itself is intentionally NOT an importable column: it is
    `editable=False` and auto-generated per-organisation, so importers must
    never try to set it directly.
    """

    permission_classes = [IsAuthenticated, IsVerified, IsManagerOrSuperuser]

    def post(self, request):
        org = _get_or_resolve_org(request)
        if not org:
            return Response({"error": "Organisation not found"}, status=400)

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"error": "No file uploaded"}, status=400)

        try:
            headers, rows = _parse_csv(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)

        ok, used = _check_import_quota(org, len(rows))
        if not ok:
            return Response(
                {"error": f"Daily import quota exceeded ({DAILY_IMPORT_ROW_QUOTA:,} rows/day, {used:,} already used today). Try again tomorrow."},
                status=429,
            )

        missing_cols = [c for c in EMPLOYEE_REQUIRED if c not in headers]
        if missing_cols:
            return Response(
                {"error": f"CSV missing required columns: {', '.join(missing_cols)}"},
                status=400,
            )

        from apps.payroll.models import Employee

        created = 0
        updated = 0
        errors = []

        for idx, row in enumerate(rows, start=2):
            row_num = idx
            # First/last name, job title and hire date are the only fields the
            # Employee model itself requires (see models.py) — everything else
            # below is optional and simply defaults to blank/zero if omitted.
            if _missing_required(row, EMPLOYEE_REQUIRED, errors, row_num):
                continue

            # hire_date is a required, non-nullable DateField on the model, so a
            # row with an unparsable date can't be saved at all — skip it (the
            # error is already recorded by _date_val).
            hire_date = _date_val(row.get("hire_date"), "hire_date", errors, row_num)
            if hire_date is None:
                continue

            # date_of_birth is optional — only attempt to parse it if a value
            # was actually supplied, so blank cells don't generate spurious
            # "invalid date" errors.
            date_of_birth = _date_val(row.get("date_of_birth"), "date_of_birth", errors, row_num) \
                if row.get("date_of_birth") else None

            # Choice-field values: fall back to a safe default rather than
            # rejecting the whole row for a typo'd employment type, and only
            # hard-error on state_of_residence since an invalid PAYE state
            # would silently misroute statutory remittances downstream.
            employment_type = row.get("employment_type", "full_time").lower().replace(" ", "_")
            if employment_type not in VALID_EMPLOYMENT_TYPES:
                employment_type = "full_time"

            gender = row.get("gender", "").lower()
            if gender not in VALID_GENDERS:
                gender = ""

            marital_status = row.get("marital_status", "").lower()
            if marital_status not in VALID_MARITAL_STATUSES:
                marital_status = ""

            # state_of_residence drives which State IRS receives this
            # employee's PAYE (see Employee.state_of_residence docstring in
            # models.py) — reject rather than silently defaulting, since a
            # wrong state would misroute a statutory remittance.
            state_of_residence = row.get("state_of_residence", "").upper()
            if state_of_residence and state_of_residence not in dict(STATE_CHOICES):
                errors.append({
                    "row": row_num, "field": "state_of_residence",
                    "message": f"Unknown state code '{state_of_residence}'",
                })
                state_of_residence = ""

            # Parse every salary-component column that was actually supplied;
            # blank cells default to the model's MoneyField default (0) by
            # simply being absent from `money_vals`/`defaults`.
            money_vals = {}
            money_error = False
            for f in EMPLOYEE_MONEY_FIELDS:
                if row.get(f):
                    v = _money(row[f], f, errors, row_num)
                    if v is None:
                        money_error = True
                        continue
                    money_vals[f] = v
            if money_error:
                continue

            defaults = {
                "last_name": row["last_name"],
                "job_title": row["job_title"],
                "hire_date": hire_date,
                "phone": row.get("phone", ""),
                "department": row.get("department", ""),
                "employment_type": employment_type,
                "date_of_birth": date_of_birth,
                "gender": gender,
                "marital_status": marital_status,
                "nin": row.get("nin", ""),
                "address": row.get("address", ""),
                "next_of_kin_name": row.get("next_of_kin_name", ""),
                "next_of_kin_phone": row.get("next_of_kin_phone", ""),
                "next_of_kin_relationship": row.get("next_of_kin_relationship", ""),
                "emergency_contact_name": row.get("emergency_contact_name", ""),
                "emergency_contact_phone": row.get("emergency_contact_phone", ""),
                "grade": row.get("grade", ""),
                "bank_name": row.get("bank_name", ""),
                "bank_code": row.get("bank_code", ""),
                "account_number": row.get("account_number", ""),
                "account_name": row.get("account_name", ""),
                "pfa_name": row.get("pfa_name", ""),
                "pfa_number": row.get("pfa_number", ""),
                "pension_pin": row.get("pension_pin", ""),
                "tin": row.get("tin", ""),
                "state_of_residence": state_of_residence,
                **money_vals,
            }

            # Upsert key: match an existing employee by email (case-insensitive)
            # when the CSV supplies one. Employee.email has no DB unique
            # constraint, so we can't use update_or_create()/get_or_create()
            # here (those require the lookup kwargs to be a real constraint) —
            # a manual filter().first() plus explicit save() does the same job.
            # Rows with no email always create a brand-new employee, since
            # there is nothing reliable to match them against.
            email = row.get("email", "").strip()
            existing = (
                Employee.objects.filter(organisation=org, email__iexact=email).first()
                if email else None
            )
            if existing:
                existing.first_name = row["first_name"]
                existing.email = email
                for k, v in defaults.items():
                    setattr(existing, k, v)
                existing.save()
                updated += 1
            else:
                Employee.objects.create(
                    organisation=org,
                    first_name=row["first_name"],
                    email=email,
                    **defaults,
                )
                created += 1

        return Response({
            "created": created,
            "updated": updated,
            "errors": errors,
            "skipped": [],
            "total_rows": len(rows),
        })


# ---------------------------------------------------------------------------
# Purchase Order import
# ---------------------------------------------------------------------------

class ImportPurchaseOrdersView(APIView):
    """
    Bulk-create Purchase Orders (with their line items) from a CSV file.

    One CSV row per PO LINE — see PURCHASE_ORDER_REQUIRED's comment above for
    the grouping rule. Existing purchase orders (matched by po_number) are
    left untouched: unlike the other importers this is create-only, since a
    PO already has its own edit screen and its own receive/convert workflow —
    silently rewriting an in-progress PO's lines out from under a partial
    receipt would corrupt quantity_received bookkeeping. Rows skipped for that
    reason are reported under "skipped", not "errors": they are the intended
    outcome of re-running a file, so they must not read as failures.

    Suppliers and product SKUs must already exist (import those first). A
    warehouse that does not exist yet is created by name, the same way
    ImportProductsView does it, and counted in "warehouses_created".
    """

    permission_classes = [IsAuthenticated, IsVerified, IsManagerOrSuperuser]

    def post(self, request):
        org = _get_or_resolve_org(request)
        if not org:
            return Response({"error": "Organisation not found"}, status=400)

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"error": "No file uploaded"}, status=400)

        try:
            headers, rows = _parse_csv(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)

        ok, used = _check_import_quota(org, len(rows))
        if not ok:
            return Response(
                {"error": f"Daily import quota exceeded ({DAILY_IMPORT_ROW_QUOTA:,} rows/day, {used:,} already used today). Try again tomorrow."},
                status=429,
            )

        missing_cols = [c for c in PURCHASE_ORDER_REQUIRED if c not in headers]
        if missing_cols:
            return Response(
                {"error": f"CSV missing required columns: {', '.join(missing_cols)}"},
                status=400,
            )

        from django.db import transaction
        from apps.suppliers.models import Supplier
        from apps.inventory.models import Product, Warehouse
        from apps.purchases.models import PurchaseOrder, PurchaseOrderItem

        errors = []
        skipped = []
        supplier_cache: dict[str, "Supplier | None"] = {}
        warehouse_cache: dict = {}
        product_cache: dict[str, "Product | None"] = {}

        def _get_supplier(name):
            key = name.strip().lower()
            if key not in supplier_cache:
                supplier_cache[key] = Supplier.objects.filter(organisation=org, name__iexact=name.strip()).first()
            return supplier_cache[key]

        def _get_or_create_warehouse(name):
            """
            Resolve a warehouse by name, creating it when it does not exist.
            Returns (warehouse, created_just_now); a cache hit reports False so
            several POs sharing one new warehouse only count it once.

            A warehouse is only a stock location, so an import can safely
            invent one. ImportProductsView already does exactly this. Erroring
            instead made the purchase-order template unusable on its own: a
            brand new organisation has no warehouses at all, so every row of
            the sample file failed on "Warehouse 'Main Warehouse' not found".
            Suppliers and product SKUs are still hard errors, because those
            carry real business data an importer must not make up.

            Called from pass 2 inside the transaction, so a file that fails
            validation still writes nothing at all. A live warehouse wins;
            otherwise a soft-deleted one is revived rather than duplicated,
            same as the product importer.
            """
            key = name.strip().lower()
            if key in warehouse_cache:
                return warehouse_cache[key], False
            existing = _find_live_first(Warehouse, organisation=org, name__iexact=name.strip())
            if existing is not None:
                if existing.is_deleted:
                    _revive_warehouse(existing)
                wh, wh_new = existing, False
            else:
                wh = Warehouse.objects.create(organisation=org, name=name.strip(), is_active=True)
                wh_new = True
            warehouse_cache[key] = wh
            return wh, wh_new

        def _get_product(sku):
            key = sku.strip().lower()
            if key not in product_cache:
                product_cache[key] = Product.objects.filter(organisation=org, sku__iexact=sku.strip()).first()
            return product_cache[key]

        # Pass 1: validate every row and group into per-PO line lists. Nothing
        # is written to the database until every row in the file has passed —
        # same all-or-nothing contract as the other importers, so a mistake on
        # row 40 of a 50-row file doesn't leave 39 POs half-created.
        po_groups: dict[str, dict] = {}
        already_existing = set(
            PurchaseOrder.objects.filter(organisation=org).values_list("po_number", flat=True)
        )

        for idx, row in enumerate(rows, start=2):
            row_num = idx
            if _missing_required(row, PURCHASE_ORDER_REQUIRED, errors, row_num):
                continue

            po_number = row["po_number"].strip()
            if po_number in already_existing:
                # Intended behaviour, not a failure: reported under "skipped"
                # so re-running the same file does not fill the screen with red.
                skipped.append({"row": row_num, "field": "po_number",
                                "message": f"Purchase order '{po_number}' already exists, so this row was skipped. Importing only ever creates new purchase orders; edit an existing one on its own screen."})
                continue

            supplier = _get_supplier(row["supplier_name"])
            if supplier is None:
                errors.append({"row": row_num, "field": "supplier_name",
                               "message": f"Supplier '{row['supplier_name']}' not found. Import suppliers first."})
                continue

            # The warehouse is resolved (and created if new) in pass 2, inside
            # the transaction, so a file that fails validation writes nothing.
            warehouse_name = row["warehouse_name"].strip()
            if len(warehouse_name) > 200:
                # Warehouse.name is 200 characters. Catching it here gives a row
                # error; letting the insert fail would roll the whole batch back
                # behind a generic 500.
                errors.append({"row": row_num, "field": "warehouse_name",
                               "message": "Warehouse name is longer than 200 characters."})
                continue

            product = _get_product(row["product_sku"])
            if product is None:
                errors.append({"row": row_num, "field": "product_sku",
                               "message": f"Product SKU '{row['product_sku']}' not found. Import products first."})
                continue

            order_date = _date_val(row["order_date"], "order_date", errors, row_num)
            if order_date is None:
                continue

            expected_date = None
            if (row.get("expected_date") or "").strip():
                expected_date = _date_val(row["expected_date"], "expected_date", errors, row_num)
                if expected_date is None:
                    continue

            quantity = _money(row["quantity"], "quantity", errors, row_num)
            if quantity is None or quantity <= 0:
                if quantity is not None:
                    errors.append({"row": row_num, "field": "quantity", "message": "Quantity must be greater than zero"})
                continue

            unit_cost = _money(row["unit_cost"], "unit_cost", errors, row_num)
            if unit_cost is None:
                continue

            discount_percent = Decimal("0")
            if (row.get("discount_percent") or "").strip():
                discount_percent = _money(row["discount_percent"], "discount_percent", errors, row_num)
                if discount_percent is None:
                    continue

            delivery_amount = Decimal("0")
            if (row.get("delivery_amount") or "").strip():
                delivery_amount = _money(row["delivery_amount"], "delivery_amount", errors, row_num)
                if delivery_amount is None:
                    continue

            # Same VAT rule as the PO create API (PurchaseOrderItemSerializer.validate):
            # tax comes from the PRODUCT (SaleService.default_tax_rate), never from the CSV.
            gross = quantity * unit_cost
            discount_amount = (gross * discount_percent / Decimal("100")).quantize(Decimal("0.01"))
            after_discount = gross - discount_amount
            from apps.sales.services import SaleService
            tax_rate = SaleService.default_tax_rate(product)
            if supplier.vat_registered == "no":
                tax_rate = Decimal("0")   # a supplier not VAT registered cannot charge VAT
            if product.tax_type == product.TaxType.INCLUSIVE and tax_rate > 0:
                tax_amount = (after_discount * tax_rate / (Decimal("100") + tax_rate)).quantize(Decimal("0.01"))
                line_total = after_discount
            else:
                tax_amount = (after_discount * tax_rate / Decimal("100")).quantize(Decimal("0.01"))
                line_total = after_discount + tax_amount

            group = po_groups.setdefault(po_number, {
                "supplier": supplier, "warehouse_name": warehouse_name,
                "order_date": order_date, "expected_date": expected_date,
                "delivery_amount": delivery_amount,
                "notes": row.get("notes", ""),
                "lines": [],
                "first_row": row_num,
            })
            # A PO's header fields are read from its FIRST row only — later
            # rows for the same po_number only ever contribute a line, so a
            # typo'd supplier/warehouse/date on row 2 of a 3-line PO can't
            # quietly change what rows 1 and 3 already committed to.
            group["lines"].append({
                "product": product, "quantity_ordered": quantity, "unit_cost": unit_cost,
                "discount_percent": discount_percent, "discount_amount": discount_amount,
                "tax_rate": tax_rate, "tax_amount": tax_amount, "line_total": line_total,
            })

        # All-or-nothing, as promised above. Without the `errors` check a PO with
        # one good line and one bad line was written with only the good line, a
        # warehouse could be created for a file that was then rejected in part,
        # and re-importing the corrected file skipped that PO as "already exists".
        if errors or not po_groups:
            return Response({
                "created": 0, "purchase_orders_created": 0, "warehouses_created": 0,
                "errors": errors, "skipped": skipped, "total_rows": len(rows),
            })

        # Pass 2: everything validated, write it.
        created_pos = 0
        created_lines = 0
        warehouses_created = 0
        with transaction.atomic():
            for po_number, group in po_groups.items():
                warehouse, wh_is_new = _get_or_create_warehouse(group["warehouse_name"])
                if wh_is_new:
                    warehouses_created += 1
                subtotal = sum((l["quantity_ordered"] * l["unit_cost"] - l["discount_amount"]) for l in group["lines"])
                tax_total = sum(l["tax_amount"] for l in group["lines"])
                total_amount = subtotal + tax_total + group["delivery_amount"]

                po = PurchaseOrder.objects.create(
                    organisation=org,
                    po_number=po_number,
                    supplier=group["supplier"],
                    warehouse=warehouse,
                    status=PurchaseOrder.Status.SENT,
                    order_date=group["order_date"],
                    expected_date=group["expected_date"],
                    subtotal=subtotal,
                    tax_amount=tax_total,
                    delivery_amount=group["delivery_amount"],
                    total_amount=total_amount,
                    notes=group["notes"],
                    created_by=request.user,
                )
                for line in group["lines"]:
                    PurchaseOrderItem.objects.create(organisation=org, purchase_order=po, **line)
                    created_lines += 1
                created_pos += 1

        return Response({
            "created": created_pos,
            "purchase_orders_created": created_pos,
            "lines_created": created_lines,
            "warehouses_created": warehouses_created,
            "errors": errors,
            "skipped": skipped,
            "total_rows": len(rows),
        })


class ImportBudgetsView(APIView):
    """
    Bulk-create Budgets (with their BudgetLines) from a CSV file.

    One CSV row per BUDGET LINE — see BUDGET_REQUIRED's comment above for the
    grouping rule. Existing budgets (matched by budget_name + fiscal_year)
    are left untouched: create-only, same reasoning as
    ImportPurchaseOrdersView above, and rows skipped for that reason are
    likewise reported under "skipped" rather than "errors".
    """

    permission_classes = [IsAuthenticated, IsVerified, IsManagerOrSuperuser]

    def post(self, request):
        org = _get_or_resolve_org(request)
        if not org:
            return Response({"error": "Organisation not found"}, status=400)

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"error": "No file uploaded"}, status=400)

        try:
            headers, rows = _parse_csv(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)

        ok, used = _check_import_quota(org, len(rows))
        if not ok:
            return Response(
                {"error": f"Daily import quota exceeded ({DAILY_IMPORT_ROW_QUOTA:,} rows/day, {used:,} already used today). Try again tomorrow."},
                status=429,
            )

        missing_cols = [c for c in BUDGET_REQUIRED if c not in headers]
        if missing_cols:
            return Response(
                {"error": f"CSV missing required columns: {', '.join(missing_cols)}"},
                status=400,
            )

        from django.db import transaction
        from apps.accounting.models import Account
        from apps.budgets.models import Budget, BudgetLine
        from apps.budgets.views import BudgetViewSet as _BudgetViewSet

        errors = []
        skipped = []
        account_cache: dict[str, "Account | None"] = {}

        def _get_account(code):
            key = code.strip().lower()
            if key not in account_cache:
                account_cache[key] = Account.objects.filter(organisation=org, code__iexact=code.strip()).first()
            return account_cache[key]

        # Pass 1: validate every row and group into per-budget line lists.
        # Nothing is written until every row in the file has passed.
        budget_groups: dict[tuple, dict] = {}
        already_existing = set(
            Budget.objects.filter(organisation=org).values_list("name", "fiscal_year")
        )

        for idx, row in enumerate(rows, start=2):
            row_num = idx
            if _missing_required(row, BUDGET_REQUIRED, errors, row_num):
                continue

            budget_name = row["budget_name"].strip()
            fiscal_year = _int_val(row["fiscal_year"], "fiscal_year", errors, row_num)
            if fiscal_year is None:
                continue
            key = (budget_name, fiscal_year)
            if key in already_existing:
                # Intended behaviour, not a failure: see the PO importer above.
                skipped.append({"row": row_num, "field": "budget_name",
                                "message": f"Budget '{budget_name}' ({fiscal_year}) already exists, so this row was skipped. Importing only ever creates new budgets; edit an existing one on its own screen."})
                continue

            category_type = (row.get("category_type") or "").strip().lower()
            if category_type not in (BudgetLine.EXPENSE, BudgetLine.REVENUE):
                errors.append({"row": row_num, "field": "category_type",
                               "message": f"category_type must be '{BudgetLine.EXPENSE}' or '{BudgetLine.REVENUE}', got '{category_type}'"})
                continue

            budgeted_amount = _money(row["budgeted_amount"], "budgeted_amount", errors, row_num)
            if budgeted_amount is None:
                continue

            period_month = None
            if (row.get("period_month") or "").strip():
                period_month = _int_val(row["period_month"], "period_month", errors, row_num)
                if period_month is None:
                    continue
                if period_month < 1 or period_month > 12:
                    errors.append({"row": row_num, "field": "period_month", "message": "period_month must be between 1 and 12"})
                    continue

            forecast_amount = None
            if (row.get("forecast_amount") or "").strip():
                forecast_amount = _money(row["forecast_amount"], "forecast_amount", errors, row_num)
                if forecast_amount is None:
                    continue

            account = None
            if (row.get("account_code") or "").strip():
                account = _get_account(row["account_code"])
                if account is None:
                    errors.append({"row": row_num, "field": "account_code",
                                   "message": f"Account code '{row['account_code']}' not found in your Chart of Accounts."})
                    continue

            budget_type = (row.get("budget_type") or Budget.OPERATIONAL).strip().lower() or Budget.OPERATIONAL
            if budget_type not in (Budget.OPERATIONAL, Budget.CAPITAL):
                errors.append({"row": row_num, "field": "budget_type",
                               "message": f"budget_type must be '{Budget.OPERATIONAL}' or '{Budget.CAPITAL}', got '{budget_type}'"})
                continue

            group = budget_groups.setdefault(key, {
                "budget_type": budget_type, "notes": row.get("notes", ""), "lines": [],
            })
            # A budget's header fields (budget_type, notes) are read from its
            # FIRST row only — later rows for the same (name, fiscal_year)
            # pair only ever contribute a line, same rule as PO import.
            group["lines"].append({
                "category_name": row["category_name"].strip(),
                "category_type": category_type,
                "sub_category": (row.get("sub_category") or "").strip(),
                "period_month": period_month,
                "budgeted_amount": budgeted_amount,
                "forecast_amount": forecast_amount,
                "account": account,
            })

        # All-or-nothing, same as purchase orders: a budget with one good line and
        # one bad line must not be written with only the good line.
        if errors or not budget_groups:
            return Response({
                "created": 0, "budgets_created": 0,
                "errors": errors, "skipped": skipped, "total_rows": len(rows),
            })

        # Pass 2: everything validated, write it.
        created_budgets = 0
        created_lines = 0
        with transaction.atomic():
            for (budget_name, fiscal_year), group in budget_groups.items():
                budget = Budget.objects.create(
                    organisation=org, name=budget_name, fiscal_year=fiscal_year,
                    budget_type=group["budget_type"], notes=group["notes"],
                )
                for line in group["lines"]:
                    category = _BudgetViewSet._resolve_category(org, line["category_name"])
                    BudgetLine.objects.create(organisation=org, budget=budget, category=category, **line)
                    created_lines += 1
                created_budgets += 1

        return Response({
            "created": created_budgets,
            "budgets_created": created_budgets,
            "lines_created": created_lines,
            "errors": errors,
            "skipped": skipped,
            "total_rows": len(rows),
        })


# ---------------------------------------------------------------------------
# Template download
# ---------------------------------------------------------------------------

TEMPLATES = {
    "products": PRODUCT_ALL,
    "customers": CUSTOMER_ALL,
    "suppliers": SUPPLIER_ALL,
    "accounts": ACCOUNT_ALL,
    "employees": EMPLOYEE_ALL,
    "purchase_orders": PURCHASE_ORDER_ALL,
    "budgets": BUDGET_ALL,
}

SAMPLE_ROWS = {
    # Column order must match PRODUCT_ALL above. Every row must carry exactly
    # one value per column: these rows were short by one for months after
    # wholesale_price was added, which shifted every later value one column
    # left and shipped a template that errored the moment it was re-uploaded.
    # _validate_sample_rows() below now catches that.
    "products": [
        ["SKU001", "Hennessy VS 750ml", "5500.00", "3200.00", "5000.00", "physical", "Cognac", "Hennessy", "bottle", "10", "", "", "Main Warehouse", "24"],
        ["SKU002", "Delivery Service", "2000.00", "0.00", "0.00", "service", "Logistics", "", "hour", "0", "", "Delivery service charge", "", ""],
    ],
    # Column order must match CUSTOMER_ALL = CUSTOMER_REQUIRED + CUSTOMER_OPTIONAL above.
    # Row 1 shows a customer with no opening balance, row 2 one who already owes
    # 250,000 as at the take-on date — the two cases the reviewer asked for
    # ("import customer with or without balances").
    "customers": [
        ["CUST001", "Adaeze Okafor", "retail", "adaeze@example.com", "08012345678", "Lagos", "Adaeze", "0", "0", "", "", "", ""],
        ["CUST002", "Zenith Foods Ltd", "wholesale", "accounts@zenith.ng", "08087654321", "Abuja", "Mr Bello", "500000", "30", "Opening debtor", "250000", "2026-01-01", "DR"],
    ],
    # Column order must match SUPPLIER_ALL = SUPPLIER_REQUIRED + SUPPLIER_OPTIONAL above.
    "suppliers": [
        ["ABC Distributors Ltd", "ABC-001", "Mr. John Doe", "sales@abcdist.ng", "08012345678", "12 Adeola Odeku St, Victoria Island, Lagos", "TIN-12345678", "30", "Primary rice supplier", "180000", "2026-01-01", "CR"],
        ["Kobo Trading & Services Ltd", "", "Chinedu Okoro", "info@kobotrading.ng", "08087654321", "Kano", "", "45", "", "", "", ""],
    ],
    "accounts": [
        ["6000", "Office Supplies", "expense", "General office supplies expense"],
        ["1050", "Petty Cash", "asset", "Petty cash on hand"],
    ],
    # Column order must match EMPLOYEE_ALL = EMPLOYEE_REQUIRED + EMPLOYEE_OPTIONAL above.
    "employees": [
        ["Adaeze", "Okafor", "Sales Executive", "2024-01-15", "adaeze.okafor@example.com", "08012345678",
         "Sales", "full_time", "1995-06-20", "female", "single", "", "12 Allen Avenue, Lagos",
         "", "", "", "", "", "", "Guaranty Trust Bank", "058", "0123456789", "Adaeze Okafor",
         "ARM Pension", "", "", "", "LA", "150000.00", "50000.00", "20000.00", "0.00", "0.00"],
        ["Tunde", "Balogun", "Warehouse Supervisor", "2023-09-01", "tunde.balogun@example.com", "08087654321",
         "Operations", "full_time", "1990-03-11", "male", "married", "", "45 Ikorodu Road, Lagos",
         "", "", "", "", "", "", "Zenith Bank", "057", "0987654321", "Tunde Balogun",
         "", "", "", "", "LA", "200000.00", "60000.00", "25000.00", "10000.00", "0.00"],
    ],
    # Column order must match PURCHASE_ORDER_ALL. One row per PO LINE — the two
    # rows here share po_number "PO-0001", so they import as ONE two-line PO;
    # "PO-0002" is a separate, single-line PO. Supplier, warehouse and product
    # must already exist (import those first).
    "purchase_orders": [
        ["PO-0001", "ABC Distributors Ltd", "Main Warehouse", "2026-01-10", "SKU001", "24", "3200.00", "2026-01-20", "0", "5000", "First order of the year"],
        ["PO-0001", "ABC Distributors Ltd", "Main Warehouse", "2026-01-10", "SKU002", "5", "1800.00", "2026-01-20", "0", "5000", "First order of the year"],
        ["PO-0002", "Kobo Trading & Services Ltd", "Main Warehouse", "2026-02-01", "SKU001", "10", "3100.00", "", "5", "0", ""],
    ],
    # Column order must match BUDGET_ALL. One row per BUDGET LINE — the two
    # rows here share budget_name+fiscal_year "2026 Operating Budget"/2026, so
    # they import as ONE budget with two lines; "2026 Capex Plan" is separate.
    "budgets": [
        ["2026 Operating Budget", "2026", "Sales Revenue", "revenue", "5000000", "1", "Online Sales", "", "5500000", "operational", "Main annual plan"],
        ["2026 Operating Budget", "2026", "Rent", "expense", "300000", "1", "", "", "300000", "operational", "Main annual plan"],
        ["2026 Capex Plan", "2026", "New Equipment", "expense", "2000000", "", "", "", "", "capital", ""],
    ],
}


def _validate_sample_rows():
    """
    Return a list of problems with SAMPLE_ROWS, empty when all is well.

    A sample row must carry exactly one value per template column. A row that
    is short or long is a bug, not something to pad: the values after the gap
    land in the wrong column, so the template we hand people cannot be
    re-uploaded. That is exactly how the products template shipped broken for
    months. test_import_template_samples.py asserts this list stays empty, so
    the next time a column is added the test fails instead of the reviewer.
    """
    problems = []
    for entity, columns in TEMPLATES.items():
        for i, row in enumerate(SAMPLE_ROWS.get(entity, []), start=1):
            if len(row) != len(columns):
                problems.append(
                    f"SAMPLE_ROWS['{entity}'] row {i} has {len(row)} values but "
                    f"the {entity} template has {len(columns)} columns "
                    f"({', '.join(columns)})."
                )
    return problems


class ImportTemplateView(APIView):
    permission_classes = [IsAuthenticated, IsVerified]

    def get(self, request, entity):
        import logging as _log

        from django.conf import settings
        from django.core.exceptions import ImproperlyConfigured
        from django.http import HttpResponse

        if entity not in TEMPLATES:
            return Response({"error": f"Unknown entity '{entity}'. Choose: products, customers, suppliers, accounts, employees, purchase_orders, budgets"}, status=400)

        columns = TEMPLATES[entity]
        sample_rows = SAMPLE_ROWS.get(entity, [])

        # A mismatched sample row is a developer mistake. Shout about it while
        # developing or testing; in production still serve a usable file rather
        # than 500 on a template download, but log it loudly so it is visible.
        bad_rows = [r for r in sample_rows if len(r) != len(columns)]
        if bad_rows:
            msg = (
                f"SAMPLE_ROWS['{entity}'] has {len(bad_rows)} row(s) whose width "
                f"does not match the {len(columns)} template columns. Fix the "
                "sample rows in apps/core/import_views.py."
            )
            if settings.DEBUG or "testing" in (settings.SETTINGS_MODULE or ""):
                raise ImproperlyConfigured(msg)
            _log.getLogger(__name__).error(msg)

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(columns)
        for row in sample_rows:
            padded = row + [""] * (len(columns) - len(row))
            writer.writerow(padded[:len(columns)])

        response = HttpResponse(output.getvalue(), content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="{entity}_import_template.csv"'
        return response
