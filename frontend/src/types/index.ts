// ─── Auth ─────────────────────────────────────────────────────────────────────
export interface User {
  id: string
  email: string
  first_name: string
  last_name: string
  phone: string
  is_verified: boolean
  is_superuser?: boolean
  is_staff?: boolean
  is_sub_account?: boolean
  must_change_password?: boolean
  mfa_enabled?: boolean
  has_partner_profile?: boolean
  avatar?: string
  /** Legal version (date) this user has accepted; compared to current_terms_version to gate access. */
  terms_accepted_version?: string
  terms_accepted_at?: string | null
  /** The current legal version the backend requires; drives the re-acceptance gate. */
  current_terms_version?: string
}

export interface AuthTokens {
  access: string
  refresh: string
}

// ─── Organisation ──────────────────────────────────────────────────────────────
export interface Organisation {
  id: string
  name: string
  slug: string
  account_type: 'personal' | 'business'
  country: string
  currency: string
  phone: string
  email: string
  address?: string
  logo?: string
  company_stamp?: string
  tax_id?: string
  registration_number?: string
  is_active: boolean
  onboarding_completed: boolean
  bank_name?: string
  bank_account_number?: string
  bank_account_name?: string
  bank_sort_code?: string
  brand_color?: string
  /** The value the server holds, kept only when we show a different one (see lib/brandColor). */
  brand_color_raw?: string
  invoice_company_name?: string
  company_name_font?: string
  company_name_font_color?: string
  company_name_font_size?: number
  company_name_font_bold?: boolean
  company_name_font_italic?: boolean
  company_name_font_underline?: boolean
  show_company_name_on_pdf?: boolean
  invoice_template?: string
  receipt_template?: string
  receipt_footer_note?: string
  pension_provider?: string
  ai_custom_context?: string
  managing_firm_name?: string | null
  managing_firm_logo?: string | null
  strict_gl_mode?: boolean
  fixed_asset_capitalisation_threshold?: string
  fixed_asset_revaluation_enabled?: boolean
  capital_allowance_nta2025_enabled?: boolean
  /** Which tender types POS checkout / invoice collection currently offer.
   *  Free-form strings (matches TillTenderCount.method), all four enabled by default. */
  enabled_payment_types?: string[]
  charges_vat?: boolean
  /** Does the delivery charge carry VAT like the goods it travels with? The server's rule, read-only; screens use it to show the same total the server saves. */
  delivery_vat_follows_goods?: boolean
  /** Share (%) of input VAT that relates to taxable supplies; 100 unless the business also makes exempt supplies. */
  input_vat_share_percent?: string
}

export interface ProductImage {
  id: string
  product: string
  image: string
  sort_order: number
  is_main: boolean
  created_at: string
}

export interface ItemClassGLDefault {
  id: string
  product_type: 'physical' | 'service' | 'digital' | 'variable' | 'combo'
  sales_account: string | null
  sales_account_code: string | null
  sales_account_name: string | null
  cogs_account: string | null
  cogs_account_code: string | null
  cogs_account_name: string | null
  inventory_account: string | null
  inventory_account_code: string | null
  inventory_account_name: string | null
  wages_account: string | null
  wages_account_code: string | null
  wages_account_name: string | null
}

export interface ProductVariantSummary {
  id: string
  sku: string
  name: string
  variant_attributes: Record<string, string>
  cost_price: string
  selling_price: string
  is_active: boolean
  total_stock: number
}

export interface ComboComponent {
  id: string
  combo_product: string
  component_product: string
  component_product_sku: string
  component_product_name: string
  quantity: string
}

// ─── Product ──────────────────────────────────────────────────────────────────
export interface Product {
  id: string
  sku: string
  name: string
  brand: string
  category: string | null
  category_name: string | null
  unit_of_measure: string
  product_type?: 'physical' | 'service' | 'digital' | 'variable' | 'combo'
  alcohol_percentage?: number
  volume_ml?: number
  cost_price: string
  owner_cost_price?: string
  selling_price: string
  reorder_level: number
  is_active: boolean
  is_taxable: boolean
  tax_class: string | null
  /** What a sale of this product charges, worked out by the server. */
  vat_rate?: string
  /** Scanned at the till to add straight to the basket. */
  barcode?: string
  inventory_account?: string | null
  inventory_account_code?: string | null
  inventory_account_name?: string | null
  sales_account?: string | null
  sales_account_code?: string | null
  sales_account_name?: string | null
  cogs_account?: string | null
  cogs_account_code?: string | null
  cogs_account_name?: string | null
  wages_account?: string | null
  wages_account_code?: string | null
  wages_account_name?: string | null
  costing_method?: 'fifo' | 'lifo' | 'average' | 'specific'
  tax_type?: 'exclusive' | 'inclusive'
  barcode_symbology?: 'code128' | 'code39' | 'ean8' | 'ean13' | 'upc'
  image?: string | null
  images?: ProductImage[]
  parent_product?: string | null
  parent_product_sku?: string | null
  parent_product_name?: string | null
  variant_attributes?: Record<string, string>
  variants?: ProductVariantSummary[]
  combo_components?: ComboComponent[]
  custom_fields?: Record<string, string>
  total_stock: number
}

export interface StockItem {
  id: string
  product: string
  product_name: string
  product_sku: string
  warehouse: string
  warehouse_name: string
  quantity_on_hand: string
  quantity_available: string
  quantity_incoming: number
  incoming_eta: string | null
  is_low_stock: boolean
  stock_level?: 'low' | 'medium' | 'ok'
}

// ─── Customer ─────────────────────────────────────────────────────────────────
export interface Customer {
  id: string
  code: string
  name: string
  customer_type: 'retail' | 'wholesale' | 'distributor'
  email: string
  phone: string
  address?: string
  credit_limit: string
  outstanding_balance: string
  opening_balance_date?: string | null
  store_credit: string
  available_credit: string
  is_credit_blocked: boolean
  credit_score?: number
  receivable_account?: string | null
  receivable_account_code?: string | null
  receivable_account_name?: string | null
  is_active: boolean
}

// ─── Invoice ──────────────────────────────────────────────────────────────────
export interface SalePayment {
  id: string
  amount: string
  method: string
  reference: string
  notes: string
  received_at: string
  /** Tax the customer withheld from this payment (amount is the gross settled against the invoice). */
  wht_amount?: string
  /** What really arrived: amount less the tax withheld. */
  cash_received?: string
  cheque_number?: string
  cheque_status?: '' | 'undeposited' | 'deposited' | 'bounced'
  via_gateway?: boolean
}

// FIRS e-invoicing status values — mirrors Invoice.firs_status on the backend.
// "not_enrolled" means the org has no active FirsConfig; all other values are
// set by EInvoicingService after submission or DigiTax webhook callbacks.
export type FirsStatus =
  | 'not_enrolled'
  | 'pending'
  | 'submitted'
  | 'cleared'
  | 'failed'
  | 'bypassed'
  | 'reported'

export interface Invoice {
  id: string
  invoice_number: string
  customer: string | null
  customer_name: string | null
  status: 'draft' | 'proforma' | 'confirmed' | 'paid' | 'partially_paid' | 'overdue' | 'voided' | 'credit' | 'returned'
  payment_method: string
  issue_date: string
  due_date?: string
  subtotal: string
  discount_amount: string
  tax_amount: string
  /** Delivery charge, before its VAT. Inside total_amount. */
  shipping_amount?: string
  /** VAT on the delivery charge. Inside tax_amount and total_amount. */
  shipping_tax_amount?: string
  /** Signed whole-invoice adjustment already spread over the lines (negative = discount). */
  adjustment_amount?: string
  /** True when the invoice was raised under the delivery-VAT rule and keeps that treatment when edited. */
  delivery_vat_applied?: boolean
  /** The delivery charge as typed; null on invoices raised before it was priced like the goods. */
  delivery_charge?: string | null
  delivery_follows_prices?: boolean
  /** The VAT already inside the delivery charge. */
  delivery_vat_included?: string
  total_amount: string
  credit_applied: string
  amount_paid: string
  amount_due: string
  /** What returns took off the debt: Total - Returns - Paid (- store credit) = Amount due. */
  returns_amount?: string
  notes: string
  sold_by?: string
  items: SaleItem[]
  payments: SalePayment[]
  created_at: string
  /** A void or refund waiting for a second person to approve it. */
  pending_refund_request?: import('@/lib/refundReasons').PendingRefundRequest | null
  /** Money owed back to the customer and where it stands (cash paid, pending at provider, refunded, failed). */
  refund_payouts?: import('@/lib/refundReasons').RefundPayout[]
  refund_status?: 'none' | 'pending_provider' | 'failed' | 'refunded'
  /** True when this invoice was created with stock checks/GL posting deferred (bill now, fulfill later). */
  is_deferred?: boolean
  /** Timestamp when a deferred invoice's stock was deducted and GL posted; null while still pending fulfillment. */
  fulfilled_at?: string | null
  // ── FIRS e-invoicing fields (read-only; populated by backend after clearance) ──
  firs_status?: FirsStatus
  /** FIRS Invoice Reference Number — assigned after clearance. */
  firs_irn?: string
  /** FIRS-assigned invoice number (separate from internal invoice_number). */
  firs_invoice_number?: string
  /** Cryptographic Stamp Identifier from DigiTax. */
  firs_csid?: string
  /** Base64-encoded QR code PNG for embedding in the invoice PDF. */
  firs_qr_code?: string
}

/** A chosen modifier option, snapshotted at sale time — see backend
 *  apps/inventory/modifier_services.py. Price is fixed at the moment of sale,
 *  so a later price change on the option never rewrites a past receipt. */
export interface SaleItemModifier {
  group: string
  name: string
  price_delta: string
}

export interface SaleItem {
  id: string
  product: string
  product_name: string
  product_sku: string
  quantity: string
  quantity_returned: string
  unit_price: string
  line_total: string
  /** Same fields the API sends on every sale line; used to rebuild a faithful re-print. */
  discount_percent?: string
  discount_amount?: string
  tax_rate?: string
  tax_amount?: string
  modifiers?: SaleItemModifier[]
}

// ─── Warehouse ────────────────────────────────────────────────────────────────
export interface Warehouse {
  id: string
  name: string
  address: string
  is_default: boolean
  is_active: boolean
}

export interface OwnerAnalytics {
  period: string
  total_revenue: string
  company_cogs: string
  owner_cogs: string
  company_gross_profit: string
  owner_gross_profit: string
  company_margin_pct: string
  owner_margin_pct: string
  top_products: { product_name: string; revenue: string; company_gross: string; owner_gross: string }[]
}

export interface WarehouseSalesRow {
  warehouse_id: string
  warehouse_name: string
  total_revenue: string
  invoice_count: number
  top_products: { product_name: string; units_sold: string; revenue: string }[]
}

// ─── Expense ──────────────────────────────────────────────────────────────────
export interface Expense {
  id: string
  category: string
  category_name: string
  amount: string
  previous_price?: string | null
  is_income: boolean
  description: string
  expense_date: string
  payment_method: string
  attachment?: string
  group?: string | null
  group_name?: string | null
}

export interface ExpenseCategory {
  id: string
  name: string
  description: string
  is_income: boolean
  account: string | null
  account_code?: string | null
  account_name?: string | null
  created_at: string
}

export interface ExpenseGroup {
  id: string
  name: string
  description: string
  group_date: string | null
  parent: string | null
  parent_name: string | null
  ancestors: { id: string; name: string }[]
  children_count: number
  expense_count: number
  total_amount: string
  created_at: string
}

// ─── Credits ──────────────────────────────────────────────────────────────────
export type CreditPaymentMode = 'cash' | 'bank_transfer' | 'pos' | 'cheque' | 'credit_applied' | 'other'

export interface CreditTransaction {
  id: string
  customer: string
  customer_name: string
  invoice?: string | null
  transaction_type: 'debit' | 'credit' | 'adjustment' | 'write_off'
  amount: string
  balance_before?: string | null
  balance_after: string
  due_date: string | null
  description: string
  created_at: string
  // Payment receipt detail — only populated for transaction_type=credit payments
  payment_number?: string
  payment_mode?: CreditPaymentMode | ''
  bank_name?: string
  bank_code?: string
  account_number?: string
  account_name?: string
  debit_account?: string | null
  credit_account?: string | null
  location?: string | null
}

// ─── Purchases ────────────────────────────────────────────────────────────────
export interface PurchaseOrderItem {
  id: string
  product: string
  product_name: string
  quantity_ordered: string
  quantity_received: string
  unit_cost: string
  discount_percent?: string
  discount_amount?: string
  tax_rate?: string
  tax_amount?: string
  line_total: string
  batch_number: string
  expiry_date: string | null
  is_fully_received: boolean
}

export interface PurchaseOrder {
  id: string
  po_number: string
  supplier: string
  supplier_name: string
  warehouse: string
  warehouse_name?: string
  status: 'draft' | 'sent' | 'partially_received' | 'received' | 'closed' | 'canceled'
  order_date: string
  expected_date: string | null
  subtotal?: string
  discount_amount?: string
  tax_amount?: string
  delivery_amount?: string
  total_amount: string
  notes: string
  receipt: string | null
  created_at: string
  items?: PurchaseOrderItem[]
  billed_before_receipt?: boolean
  bill_id?: string | null
  bill_number?: string | null
}

export interface PurchaseReturnItem {
  id: string
  product: string
  product_name: string
  product_sku: string
  quantity_returned: string
  unit_cost: string
  line_total: string
}

export interface PurchaseReturn {
  id: string
  return_number: string
  purchase_order: string
  po_number: string
  supplier: string
  supplier_name: string | null
  warehouse: string
  return_date: string
  reason: string
  refund_method: 'ap' | 'cash' | 'bank'
  subtotal: string
  tax_amount: string
  total_amount: string
  gl_post_status: string
  items: PurchaseReturnItem[]
  created_at: string
}

export interface SaleReturnItem {
  id: string
  original_item: string
  product: string
  product_name: string
  product_sku: string
  quantity_returned: string
  unit_price: string
  refund_amount: string
}

export interface SaleReturn {
  id: string
  return_number: string
  invoice: string
  invoice_number: string
  customer_name: string | null
  reason: 'defective' | 'wrong_item' | 'customer_change' | 'overcharge' | 'other'
  notes: string
  return_date: string
  total_refund: string
  /** The delivery charge handed back with this return (0 when the delivery was kept), before its VAT. Inside total_refund. */
  delivery_refund_amount?: string
  /** The VAT on that delivery charge. Inside total_refund. */
  delivery_tax_refund?: string
  restocked: boolean
  processed_by: string
  processed_by_name: string | null
  items: SaleReturnItem[]
  created_at: string
}

// ─── Reports ──────────────────────────────────────────────────────────────────
export interface PnL {
  period_start: string
  period_end: string
  /** gross_sales is net revenue: excl. VAT, after returns (sales_excl_vat − returns). */
  revenue: { gross_sales: string; sales_excl_vat?: string; returns?: string; /** part of gross_sales */ delivery_income?: string; tax_collected: string; discounts: string }
  cost_of_goods_sold: string
  gross_profit: string
  gross_margin_pct: string
  operating_expenses: string
  /** Fire, theft, flood and similar losses: its own line, after operating expenses (0.4.3). */
  casualty_and_other_losses?: string
  miscellaneous_income: string
  net_profit: string
  net_margin_pct: string
  /** Plain-words description of what this profit includes (from the books / ledger). */
  note?: string
  basis?: 'ledger'
  operating_expenses_breakdown?: {
    logged_expenses: string; supplier_bills: string; payroll: string; depreciation: string
    other_postings: string
  }
  /** cost_of_goods_sold above is the TOTAL cost of sales; these are its two parts. */
  cost_of_sales_breakdown?: {
    cost_of_goods_sold: string; inventory_shrinkage_and_adjustments: string; total_cost_of_sales: string
  }
  /** Sales the ledger does not have (an account is not mapped): not in this profit. */
  sales_not_in_books?: { count: number; cost_missing_count: number; message: string }
  ledger_reconciliation?: { report_net_profit: string; ledger_net_profit: string; difference: string; note: string }
}

export interface SalesByCustomerRow {
  customer_id: string | null
  customer_name: string
  customer_code: string | null
  customer_email: string | null
  invoice_count: number
  /** Billed, incl. VAT (compare with amount_paid / amount_outstanding). */
  revenue: string
  /** Excl. VAT, after returns: the Profit & Loss basis. */
  net_sales?: string
  amount_paid: string
  amount_outstanding: string
}

export interface CustomerInvoiceDetail {
  id: string
  invoice_number: string
  issue_date: string
  status: string
  total_amount: string
  amount_paid: string
  amount_due: string
}

export interface SalesByProductRow {
  product_id: string | null
  product_name: string
  product_sku: string | null
  units_sold: string | number
  revenue: string
  cogs: string
  gross_profit: string
}

export interface ProductSaleLine {
  invoice_id: string
  invoice_number: string
  issue_date: string
  customer_name: string
  quantity: string | number
  unit_price: string
  line_total: string
}

export interface SalesSummaryPoint {
  period: string
  total_revenue: string
  invoice_count: number
  total_tax: string
}

// ─── Tax ──────────────────────────────────────────────────────────────────────
export interface TaxClass {
  id: string
  name: string
  rate: string
  description: string
  is_active: boolean
}

export interface TaxBracket {
  id: string
  lower_bound: string
  upper_bound: string | null
  rate: string
  cumulative_tax_below: string
}

export interface TaxConfig {
  id: string
  name: string
  tax_type: 'income' | 'corporate' | 'vat' | 'withholding' | 'excise'
  country: string
  tax_year: number
  is_progressive: boolean
  flat_rate: string
  personal_allowance: string
  is_active: boolean
  notes: string
  brackets: TaxBracket[]
}

// ─── Pagination ───────────────────────────────────────────────────────────────
export interface PaginatedResponse<T> {
  count: number
  total_pages: number
  current_page: number
  next: string | null
  previous: string | null
  results: T[]
}

// Quotes
export interface QuoteItem {
  id: string
  product: string
  product_name: string
  quantity: string
  unit_price: string
  discount_percent: string
  tax_rate: string
  line_total: string
}

export interface Quote {
  id: string
  quote_number: string
  customer: string | null
  customer_name: string | null
  warehouse: string
  warehouse_name: string
  status: 'draft' | 'sent' | 'accepted' | 'rejected' | 'expired' | 'converted'
  issue_date: string
  valid_until: string
  subtotal: string
  discount_amount: string
  tax_amount: string
  total_amount: string
  notes: string
  terms: string
  converted_invoice: string | null
  created_at: string
  items: QuoteItem[]
}

// Bills / Accounts Payable
export interface BillItem {
  id: string
  description: string
  quantity: string
  unit_cost: string
  line_total: string
}

export interface BillPayment {
  id: string
  amount: string
  payment_date: string
  method: string
  reference: string
  notes: string
}

export interface Bill {
  id: string
  bill_number: string
  supplier: string
  supplier_name: string
  status: 'draft' | 'received' | 'approved' | 'paid' | 'partially_paid' | 'overdue' | 'voided'
  issue_date: string
  due_date: string
  reference: string
  source_purchase_order?: string | null
  source_po_number?: string | null
  subtotal: string
  tax_amount: string
  total_amount: string
  amount_paid: string
  amount_due: string
  notes: string
  attachment: string | null
  created_at: string
  items: BillItem[]
  payments: BillPayment[]
}

// Accounting / Chart of Accounts
export interface Account {
  id: string
  code: string
  name: string
  account_type: 'asset' | 'liability' | 'equity' | 'revenue' | 'expense' | 'cogs'
  account_group?: string
  sub_type?: string | null
  sub_type_name?: string
  parent: string | null
  parent_code?: string
  parent_name?: string
  description: string
  normal_balance?: 'debit' | 'credit' | ''
  is_active: boolean
  allow_posting?: boolean
  is_control_account?: boolean
  opening_balance?: string | null
  opening_balance_date?: string | null
  attachment?: string | null
  is_system: boolean
  balance: string
}

export interface AccountSubType {
  id: string
  name: string
  account_group: string
  base_account_type: string
  is_active: boolean
  is_system: boolean
}

export interface AccountTaxonomyGroup {
  group: string
  statement: 'pl' | 'bs'
  base_account_type: string
  sub_types: { id: string; name: string; base_account_type: string }[]
}

export interface LedgerLine {
  id: string
  date: string
  reference: string
  description: string
  debit: string
  credit: string
  balance: string
}

export interface AccountLedger {
  account: Pick<Account, 'id' | 'code' | 'name' | 'account_type'>
  opening_balance: string
  closing_balance: string
  inventory_value: string | null
  lines: LedgerLine[]
}

export interface JournalLine {
  id: string
  account: string
  account_name: string
  account_code: string
  debit: string
  credit: string
  description: string
}

export interface JournalEntry {
  id: string
  reference: string
  description: string
  entry_date: string
  status: 'draft' | 'posted'
  created_at: string
  lines: JournalLine[]
  total_debit?: string | number
  total_credit?: string | number
  created_by_name?: string
  approval_status?: 'none' | 'pending' | 'approved' | 'rejected'
  approved_by_name?: string
  approved_at?: string | null
  approval_note?: string
  attachment?: string | null
  signature?: string
  signed_by_name?: string
  signed_at?: string | null
}

export interface DepreciationEntry {
  id: string
  period_year: number
  period_month: number
  depreciation_amount: string
  accumulated_to_date: string
  net_book_value: string
}

export interface FixedAsset {
  id: string
  name: string
  asset_code: string
  category: 'land' | 'building' | 'vehicle' | 'equipment' | 'furniture' | 'other'
  account: string | null
  purchase_date: string
  purchase_cost: string
  depreciation_method: 'straight_line' | 'reducing_balance' | 'immediate' | 'zero' | 'units'
  useful_life_years: number
  residual_value: string
  disposal_date: string | null
  disposal_amount: string | null
  is_active: boolean
  annual_depreciation: string
  accumulated_depreciation: string
  net_book_value: string
  depreciation_entries: DepreciationEntry[]
  funding_source?: 'bank' | 'cash' | 'payable' | 'equity' | 'none'
  capitalisation_source?: 'direct' | 'bill' | 'opening_balance'
  acquisition_posted?: boolean
  acquisition_error?: string
  reducing_balance_rate?: string | null
  depreciation_convention?: 'full_month' | 'pro_rata' | 'new_month'
  location?: string | null
  cost_centre?: string
  asset_type?: string | null
  total_units?: string | null
  serial_number?: string
  barcode?: string
  master_asset?: string | null
}

export interface AssetReconciliation {
  register: { cost: string; accumulated_depreciation: string; net_book_value: string }
  gl: { cost: string; accumulated_depreciation: string; net_book_value: string }
  variance: { cost: string; accumulated_depreciation: string; net_book_value: string }
  suspense_balance: string
  suspense_by_source: { source_type: string; balance: string }[]
  assets_missing_acquisition: { id: string; asset_code: string; name: string; cost: string; error: string }[]
  reconciled: boolean
}

// Payroll
/** ISO-2 style code used for Nigerian states — see backend payroll/constants.py */
export type NigerianStateCode = string

export interface Employee {
  id: string
  employee_id: string
  first_name: string
  last_name: string
  full_name: string
  email: string
  phone: string
  job_title: string
  department: string
  employment_type: 'full_time' | 'part_time' | 'contract'
  hire_date: string
  termination_date: string | null
  // HR master data
  date_of_birth?: string | null
  gender?: '' | 'male' | 'female'
  marital_status?: '' | 'single' | 'married' | 'divorced' | 'widowed'
  nin?: string
  address?: string
  next_of_kin_name?: string
  next_of_kin_phone?: string
  next_of_kin_relationship?: string
  emergency_contact_name?: string
  emergency_contact_phone?: string
  manager?: string | null
  manager_name?: string | null
  grade?: string
  confirmation_date?: string | null
  contract_end_date?: string | null
  has_portal_access?: boolean
  // Banking
  bank_name: string
  bank_code?: string
  account_number: string
  account_name: string
  // Statutory
  pfa_name: string
  pfa_number: string
  pension_pin?: string
  tin: string
  /** Determines which State IRS this employee's PAYE is remitted to. */
  state_of_residence?: NigerianStateCode
  state_label?: string
  annual_rent?: string
  // Pay
  basic_salary: string
  housing_allowance: string
  transport_allowance: string
  leave_allowance: string
  other_allowances: string
  gross_salary: string
  is_active: boolean
  created_at: string
}

export interface TaxAuthority {
  id: string
  state_code: string
  state_label: string
  name: string
  portal_url: string
  payer_id: string
  is_active: boolean
}

export interface CompensationRecord {
  id: string
  employee: string
  employee_name: string
  effective_date: string
  reason: 'hire' | 'review' | 'promotion' | 'adjustment' | 'demotion'
  basic_salary: string
  housing_allowance: string
  transport_allowance: string
  leave_allowance: string
  other_allowances: string
  gross_salary: string
  notes: string
  created_at: string
}

export interface PayrollAdjustment {
  id: string
  employee: string
  employee_name: string
  adjustment_type: 'arrears' | 'backpay' | 'correction'
  amount: string
  reason: string
  effective_period_year: number | null
  effective_period_month: number | null
  status: 'pending' | 'applied' | 'cancelled'
  applied_in_run: string | null
  created_at: string
}

export interface StatutoryRemittance {
  id: string
  payroll_run: string | null
  run_number: string | null
  remittance_type: 'paye' | 'pension' | 'nhf' | 'nsitf' | 'itf' | 'benefit'
  type_label: string
  period_year: number
  period_month: number
  tax_authority: string | null
  authority_name: string
  recipient_name: string
  basis: string
  amount_due: string
  amount_paid: string
  balance_due: string
  status: 'pending' | 'partial' | 'remitted'
  due_date: string
  remittance_date: string | null
  reference: string
  notes: string
  gl_cleared: boolean
  is_overdue: boolean
  days_overdue: number
  created_at: string
}

export interface RemittanceSummary {
  outstanding: string
  outstanding_count: number
  overdue: string
  overdue_count: number
  remitted_ytd: string
  next_due_date: string | null
  next_due_recipient: string | null
}

export interface RemittanceScheduleGroup {
  recipient: string
  total: number
  count: number
  employees: Array<{
    employee_id: string
    name: string
    gross: number
    amount: number
    [key: string]: string | number
  }>
}

export interface LeaveType {
  id: string
  name: string
  days_per_year: string
  accrual_method: 'annual_grant' | 'monthly_accrual'
  is_paid: boolean
  carry_forward_max: string
  gender_restriction: '' | 'male' | 'female'
  requires_approval: boolean
  requires_document: boolean
  is_active: boolean
}

export interface LeaveBalance {
  id: string
  employee: string
  employee_name: string
  leave_type: string
  leave_type_name: string
  year: number
  entitled_days: string
  accrued_days: string
  carried_forward: string
  taken_days: string
  pending_days: string
  available_days: string
}

export interface LeaveRequest {
  id: string
  employee: string
  employee_name: string
  leave_type: string
  leave_type_name: string
  is_paid: boolean
  start_date: string
  end_date: string
  days: string
  reason: string
  status: 'draft' | 'pending' | 'approved' | 'rejected' | 'cancelled'
  approver: string | null
  decided_by: string | null
  decided_by_name: string | null
  decided_at: string | null
  decision_note: string
  attachment: string | null
  balance_after: string | null
  created_at: string
}

export interface BenefitPlan {
  id: string
  name: string
  benefit_type: 'hmo' | 'life' | 'gym' | 'transport' | 'other'
  provider_name: string
  basis: 'fixed' | 'percent_gross'
  employee_contribution: string
  employer_contribution: string
  remittance_day: number
  is_active: boolean
  notes: string
  enrolled_count: number
}

export interface EmployeeBenefit {
  id: string
  employee: string
  employee_name: string
  plan: string
  plan_name: string
  provider_name: string
  start_date: string
  end_date: string | null
  tier: string
  employee_contribution_override: string | null
  employer_contribution_override: string | null
  is_active: boolean
}

export interface AdvancePolicy {
  id: string
  is_enabled: boolean
  max_percent_of_accrued: string
  fee_percent: string
  min_amount: string
  max_requests_per_period: number
  min_months_employed: number
  require_approval: boolean
  min_cash_buffer: string
}

export interface AdvanceRequest {
  id: string
  employee: string
  employee_name: string
  amount: string
  fee: string
  total_recoverable: string
  period_year: number
  period_month: number
  reason: string
  status: 'pending' | 'approved' | 'rejected' | 'disbursed' | 'recovered' | 'cancelled'
  accrued_at_request: string
  days_worked_at_request: string
  decided_by: string | null
  decided_at: string | null
  decision_note: string
  disbursed_at: string | null
  amount_recovered: string
  balance_outstanding: string
  recovered_in_run: string | null
  created_at: string
}

export interface AdvanceEligibility {
  eligible: boolean
  reasons: string[]
  accrued_net: string
  available: string
  cap: string
  already_drawn: string
  days_worked: string
  days_in_period: string
  fee_percent: string
  min_amount: string
  max_percent_of_accrued: string
}

export interface OrgChartNode {
  id: string
  employee_id: string
  name: string
  first_name: string
  last_name: string
  job_title: string
  department: string
  manager_id: string | null
  children: OrgChartNode[]
}

export interface PayrollSettings {
  id: string
  itf_applicable: boolean
  itf_auto_assert: boolean
  nsitf_applicable: boolean
  default_pay_frequency: 'monthly' | 'biweekly' | 'weekly'
  leave_seeded: boolean
  tax_authorities_seeded: boolean
}

export interface PayslipDelivery {
  id: string
  payslip: string
  employee_name: string
  channel: 'email' | 'portal' | 'download'
  recipient: string
  status: 'sent' | 'failed' | 'skipped'
  error: string
  sent_by: string | null
  created_at: string
}

/** Aggregate payload behind the employee self-service landing page. */
export interface EssSummary {
  employee: Employee
  organisation: { id: string; name: string; currency: string }
  latest_payslip: (PayslipLine & {
    period_year: number
    period_month: number
    run_status: string
    payment_date: string | null
  }) | null
  leave_balances: LeaveBalance[]
  open_leave_requests: number
  advance: AdvanceEligibility | null
  outstanding_loans: EmployeeLoan[]
}

export interface EmployeePenalty {
  id: string
  employee: string
  reason: string
  amount: string
  penalty_date: string
  status: 'pending' | 'applied' | 'waived'
  applied_in_run: string | null
  created_at: string
}

export interface EmployeeLoan {
  id: string
  employee: string
  principal_amount: string
  interest_rate: string
  duration_months: number
  start_date: string
  total_repayable: string
  monthly_installment: string
  amount_repaid: string
  balance_remaining: string
  // Loans start 'pending' and only deduct once a manager approves them.
  status: 'pending' | 'active' | 'settled' | 'cancelled' | 'rejected'
  notes: string
  created_at: string
  approved_by?: string | null
  approved_at?: string | null
  decision_note?: string
}

export interface EmployeeDocument {
  id: string
  employee: string
  name: string
  document_type: 'cv' | 'id' | 'certificate' | 'contract' | 'other'
  file: string
  file_url: string | null
  file_size: number
  file_size_display: string
  created_at: string
}

export interface PayslipLine {
  id: string
  employee: string
  employee_name: string
  employee_id_str: string
  employee_bank_name?: string
  employee_bank_code?: string
  employee_account_number?: string
  employee_account_name?: string
  employee_email?: string
  /** 1 for a full period; below 1 for joiners, leavers and mid-period contract ends. */
  proration_factor?: string
  days_worked?: string
  days_in_period?: string
  /** State IRS this line's PAYE is owed to, snapshot at run time. */
  tax_authority?: string | null
  tax_authority_name?: string | null
  basic_salary: string
  housing_allowance: string
  transport_allowance: string
  leave_allowance: string
  other_allowances: string
  gross_salary: string
  bonus_amount: string
  overtime_amount: string
  adjustment_amount?: string
  employee_pension: string
  nhf: string
  nsitf: string
  consolidated_relief_allowance: string
  rent_relief?: string
  taxable_income: string
  paye_tax: string
  employer_pension: string
  penalty_deductions: string
  loan_deductions: string
  attendance_deduction: string
  advance_deductions?: string
  benefit_deductions?: string
  benefit_employer_cost?: string
  total_deductions: string
  net_salary: string
  status: string
  transfer_status: 'pending' | 'initiated' | 'success' | 'failed' | 'skipped'
  transfer_reference: string
  transfer_error: string
  paye_bracket_breakdown?: Array<{
    bracket: string
    rate: string
    taxable_in_bracket_annual: number
    tax_annual: number
    tax_monthly: number
  }>
}

export type PayrollRunType =
  | 'regular'
  | 'off_cycle'
  | 'supplementary'
  | 'thirteenth_month'
  | 'final_settlement'

export interface PayrollRun {
  id: string
  run_number: string
  period_year: number
  period_month: number
  period_start?: string | null
  period_end?: string | null
  run_type?: PayrollRunType
  run_type_label?: string
  sequence?: number
  pay_frequency?: 'monthly' | 'biweekly' | 'weekly'
  status: 'draft' | 'processing' | 'approved' | 'paid'
  total_gross: string
  total_deductions: string
  total_net: string
  total_paye: string
  total_pension_employee: string
  total_pension_employer: string
  total_nhf: string
  total_nsitf: string
  total_itf?: string
  total_benefits?: string
  total_benefits_employer?: string
  total_bonus: string
  total_overtime: string
  /** Every naira the employer must fund: net + PAYE + both pension legs + NHF + NSITF + ITF + benefits. */
  employer_cost?: string
  submitted_for_approval: boolean
  submitted_by: string | null
  target_approver?: string | null
  target_approver_name?: string | null
  payment_date: string | null
  transfer_reference: string
  gl_post_status?: 'pending' | 'posted' | 'failed' | 'not_configured'
  gl_post_error?: string
  created_at: string
  payslips: PayslipLine[]
  employee_count: number
  prorated_count?: number
}

// Tax extensions
export interface ExciseDuty {
  id: string
  name: string
  product_category: 'spirits' | 'wine' | 'beer' | 'tobacco' | 'other'
  duty_type: 'specific' | 'ad_valorem'
  rate: string
  effective_date: string
  is_active: boolean
  notes: string
}

export interface WHTRate {
  id: string
  transaction_type: string
  company_rate: string
  individual_rate: string
  is_active: boolean
}

export interface WHTTransaction {
  id: string
  transaction_type: 'sale' | 'purchase'
  wht_rate: string
  wht_rate_name: string
  counterparty_name: string
  tin: string
  gross_amount: string
  wht_rate_percent: string
  wht_amount: string
  net_amount: string
  transaction_date: string
  status: 'withheld' | 'remitted'
  notes: string
  has_certificate?: boolean
}

export interface WHTCertificate {
  id: string
  wht_transaction: string
  certificate_number: string
  issued_date: string
  remittance_reference: string
  notes: string
  created_at: string
  counterparty_name: string
  wht_amount: string
  gross_amount: string
  transaction_date: string
}

export interface VATTransaction {
  id: string
  direction: 'output' | 'input'
  period_start: string
  period_end: string
  counterparty_name: string
  counterparty_tin: string
  net_amount: string
  vat_amount: string
  vat_rate: string
  is_claimable: boolean
  source_ref: string
  notes: string
  created_at: string | null
  supplier_id?: string
  confirmation?: string
  kind?: 'sale' | 'sale_return' | 'bill' | 'purchase_return' | 'manual'
  reason?: string
}

export interface TaxObligation {
  id: string
  obligation_type: 'vat' | 'paye' | 'cit' | 'pit' | 'wht' | 'pension' | 'custom'
  label: string
  period_year: number | null
  period_month: number | null
  due_date: string
  status: 'pending' | 'filed' | 'paid' | 'overdue'
  amount_due: string
  filed_date: string | null
  payment_reference: string
  notes: string
  is_auto_generated: boolean
  is_overdue: boolean
  days_until_due: number
  created_at: string
}

export interface CapitalAllowanceClaim {
  id: string
  asset_name: string
  asset_class: string
  asset_class_display: string
  tax_year: number
  cost: string
  opening_tax_written_down_value: string
  is_acquisition_year: boolean
  initial_allowance_rate: string
  annual_allowance_rate: string
  initial_allowance: string
  annual_allowance: string
  total_allowance: string
  closing_tax_written_down_value: string
  notes: string
  created_at: string
}

export interface DeferredTaxItem {
  id: string
  deferred_type: 'dta' | 'dtl'
  deferred_type_display: string
  category: 'depreciation' | 'provision' | 'revenue' | 'expense' | 'other'
  category_display: string
  description: string
  tax_year: number
  timing_difference: string
  tax_rate: string
  deferred_tax_amount: string
  is_recognised: boolean
  reversal_year: number | null
  notes: string
  created_at: string
}

export interface RelatedPartyTransaction {
  id: string
  related_party_name: string
  relationship: string
  country: string
  transaction_type: string
  transaction_type_display: string
  tax_year: number
  amount: string
  currency: string
  tp_method: string
  tp_method_display: string
  arm_length_price: string
  adjustment_required: boolean
  adjustment_amount: string
  documentation_status: 'not_prepared' | 'in_progress' | 'completed' | 'filed'
  exceeds_threshold: boolean
  notes: string
  created_at: string
}

export interface EmployeeTaxProfile {
  id: string
  employee: string
  nhf_enrolled: boolean
  voluntary_pension: string
  life_assurance_premium: string
  paye_exempt: boolean
  notes: string
}

export interface PAYERemittance {
  id: string
  payroll_run: string
  period_year: number
  period_month: number
  amount_due: string
  amount_paid: string
  balance_due: string
  status: 'pending' | 'remitted' | 'overdue'
  due_date: string
  reference: string
  notes: string
  created_at: string
}

// Recurring invoices
export interface RecurringInvoice {
  id: string
  template_name: string
  customer: string | null
  customer_name: string | null
  custom_customer_name: string
  warehouse: string
  warehouse_name: string
  frequency: 'daily' | 'weekly' | 'monthly' | 'quarterly' | 'annual'
  interval: number
  next_run_date: string
  end_date: string | null
  max_occurrences: number | null
  occurrences_count: number
  is_active: boolean
  items: object[]
  notes: string
  payment_method: string
  created_at: string
}

// Budget
export interface BudgetLine {
  id: string
  category: string | null
  category_name: string
  category_type: 'expense' | 'revenue'
  /** Phase 7 (B6b): free-text refinement within revenue/expense. */
  sub_category?: string
  period_month: number | null
  budgeted_amount: string
  /** Phase 7 (B10): a planner's forward estimate, separate from the
   * committed budgeted_amount — purely informational. */
  forecast_amount?: string | null
  unit_price?: string | null
  quantity?: string
  description?: string
  actual_amount?: string
  variance?: string
  /** Phase 7 (B10b): variance / budgeted_amount * 100, server-computed —
   * only present on get_variance_report / get_monitoring_rows responses. */
  variance_pct?: number
  /** Optional link to the real Chart of Accounts — additive, never required. */
  account?: string | null
  account_code?: string | null
  account_name?: string | null
  /** Phase 7 (B6c): supporting document URL, if one was uploaded. */
  attachment?: string | null
}

export interface Budget {
  id: string
  name: string
  fiscal_year: number
  period_type: 'daily' | 'weekly' | 'monthly' | 'quarterly' | 'annual'
  status: 'draft' | 'active' | 'closed'
  notes: string
  created_at: string
  lines: BudgetLine[]
  budget_type: 'operational' | 'capital'
  start_date: string | null
  end_date: string | null
  approved_by: string | null
  approved_by_name?: string | null
  approved_at: string | null
  /** Optional link to a named BudgetPeriod (Phase 5) — additive, null on
   * every pre-existing budget. When set, BudgetAllocation actuals use the
   * period's start/end date instead of the bare fiscal_year. */
  period?: string | null
  period_name?: string | null
  /** Phase 6 (B7): a plain percentage used only for the client-computed
   * Expected Profit / Tax / Budget Amount roll-up panel — not wired into
   * TaxService/TaxConfig. Defaults to 0, never null. */
  tax_rate: string
}

/** A named financial period (e.g. "FY2026", "Q1 2026") a Budget can be
 * pinned to (GET/POST/PATCH /budgets/periods/). */
export interface BudgetPeriod {
  id: string
  name: string
  financial_year: number
  start_date: string
  end_date: string
  status: 'draft' | 'active' | 'closed'
  approved_by: string | null
  approved_by_name?: string | null
  approved_at: string | null
}

/** A GL-account-level allocation of a Budget's total
 * (GET/POST/PATCH/DELETE /budgets/allocations/). spent_amount/remaining_amount
 * are computed server-side from posted GL activity, not editable. */
export interface BudgetAllocation {
  id: string
  budget: string
  budget_name?: string | null
  account: string
  account_code?: string | null
  account_name?: string | null
  allocated_amount: string
  spent_amount?: string
  remaining_amount?: string
  notes?: string
}

/** One row of the flat, cross-budget Budget Monitoring table
 * (GET /budgets/monitoring/). */
export interface BudgetMonitoringRow {
  id: string
  budget_id: string
  budget_name: string
  budget_type: 'operational' | 'capital'
  budget_status: 'draft' | 'active' | 'closed'
  category_name: string
  category_type: 'expense' | 'revenue'
  sub_category?: string
  period_month: number | null
  budgeted_amount: string
  forecast_amount?: string | null
  actual_amount: string
  variance: string
  variance_pct?: number
  over_budget: boolean
  account: { id: string; code: string; name: string } | null
}

// Payment gateway
export interface PaymentGatewayConfig {
  id: string
  provider: 'paystack' | 'flutterwave' | 'monnify'
  provider_label?: string
  public_key: string
  is_active: boolean
  /** Secrets are write-only; these say whether one is stored. */
  has_secret_key?: boolean
  has_webhook_secret?: boolean
  contract_code?: string
  preferred_bank?: string
  use_sandbox?: boolean
  allow_card?: boolean
  allow_transfer?: boolean
  virtual_account_minutes?: number
  /** This business's own webhook address, to paste into the provider's dashboard. */
  webhook_url?: string
}

/** A bank account the merchant asks customers to transfer into directly. */
export interface MerchantBankAccount {
  id: string
  bank_name: string
  account_number: string
  account_name: string
  is_default: boolean
  is_active: boolean
  show_on_invoice: boolean
  show_on_storefront: boolean
  instructions?: string
  created_at?: string
}

/** A one-time account number issued for a single sale. */
export interface VirtualAccount {
  id: string
  invoice: string
  invoice_number: string
  provider: string
  reference: string
  account_number: string
  bank_name: string
  account_name: string
  amount: string
  currency: string
  status: 'pending' | 'paid' | 'expired' | 'cancelled'
  is_expired: boolean
  expires_at: string | null
  paid_at: string | null
}

/** A customer's claim that they transferred into the merchant's own account. */
export interface BankTransferClaim {
  id: string
  invoice: string
  invoice_number: string
  bank_name: string
  account_number: string
  amount: string
  payer_name: string
  narration: string
  status: 'awaiting' | 'confirmed' | 'rejected'
  reviewed_by_name?: string
  reviewed_at?: string | null
  review_note?: string
  created_at: string
}

export interface PaymentLink {
  id: string
  invoice: string
  invoice_number: string
  provider: string
  payment_reference: string
  amount: string
  currency: string
  link_url: string
  status: 'pending' | 'paid' | 'failed' | 'cancelled'
  paid_at: string | null
  created_at: string
}

// ─── Financial Periods ────────────────────────────────────────────────────────
export interface FinancialPeriod {
  id: string
  year: number
  month: number
  is_locked: boolean
  locked_by: string | null
  locked_by_name: string | null
  locked_at: string | null
  created_at: string
  /** Set when the period was created by the fiscal-year generator. */
  start_date?: string | null
  end_date?: string | null
  period_number?: number | null
}

// ─── Bank Reconciliation ──────────────────────────────────────────────────────
export interface BankReconciliationLine {
  id: string
  description: string
  transaction_date: string
  amount: string
  is_cleared: boolean
  reference: string
  journal_line: string | null
}

export interface BankReconciliation {
  id: string
  account: string
  account_name: string
  account_code: string
  period_start: string
  period_end: string
  statement_closing_balance: string
  book_balance: string
  is_reconciled: boolean
  reconciled_by: string | null
  reconciled_at: string | null
  notes: string
  lines: BankReconciliationLine[]
  created_at: string
}

// ─── AR Aging ─────────────────────────────────────────────────────────────────
export interface ARAgingBuckets {
  current: number
  '1_30': number
  '31_60': number
  '61_90': number
  over_90: number
}

export interface ARAgingInvoice {
  id: string
  invoice_number: string
  customer_name: string | null
  amount_due: string
  due_date: string | null
  days_overdue: number
}

export interface ARAgingReport {
  as_of: string
  buckets: ARAgingBuckets
  total_outstanding: string
  invoices: ARAgingInvoice[]
}

// ─── VAT Summary ──────────────────────────────────────────────────────────────
export interface VATSummary {
  period_start: string
  period_end: string
  output_vat: string
  input_vat: string
  net_vat_payable: string
}

// ─── Team / Module Permissions ───────────────────────────────────────────────
export type ModuleKey =
  | 'sales' | 'purchases' | 'bills' | 'expenses' | 'inventory'
  | 'customers' | 'suppliers' | 'payroll' | 'reports' | 'accounting'
  | 'tax' | 'budget' | 'quotes' | 'recurring' | 'settings'
  | 'audit_log' | 'owner_analytics' | 'team'
  // HR module. 'payroll' remains the permission key for pay runs and employee
  // records; 'leave' gates the leave surfaces separately so a line manager can
  // approve time off without seeing anyone's salary.
  | 'leave'

export type AccessLevel = 'none' | 'view' | 'write' | 'edit'

export interface ModulePermission {
  id: string
  module: ModuleKey
  access_level: AccessLevel
}

export interface TeamMember {
  id: string
  user: string
  user_email: string
  user_full_name: string
  role: string
  is_active: boolean
  joined_at: string | null
  module_permissions: ModulePermission[]
  partner_firm_name?: string | null
}

// ─── Subscription / Billing ──────────────────────────────────────────────────
export interface Plan {
  id: string
  name: string
  slug: string
  description: string
  price: string
  interval: 'monthly' | 'annual'
  trial_days: number
  features: Record<string, number | boolean | string>
  is_public: boolean
  display_order: number
}

export interface Subscription {
  id: string
  plan: Plan
  status: 'trialing' | 'active' | 'past_due' | 'canceled' | 'unpaid' | 'incomplete'
  is_active: boolean
  trial_end: string | null
  current_period_start: string | null
  current_period_end: string | null
  canceled_at: string | null
  created_at: string
}

export interface SubscriptionPayment {
  id: string
  amount: string
  currency: string
  status: 'succeeded' | 'failed' | 'refunded' | 'pending'
  description: string
  created_at: string
  reference?: string
}

export interface InitiatePaymentResult {
  authorization_url: string
  reference: string
  access_code: string
}

// ─── Partner Program ──────────────────────────────────────────────────────────
export interface PartnerProfile {
  id: string
  user_email: string
  tier: 'starter' | 'pro' | 'agency'
  firm_name: string
  firm_logo?: string | null
  max_clients: number
  commission_rate: string
  total_commission_earned: string
  white_label_reports: boolean
  consolidated_reporting: boolean
  is_active: boolean
  referral_code: string
  active_client_count: number
  can_add_client: boolean
  created_at: string
}

export interface PartnerClientLink {
  id: string
  organisation: string
  org_name: string
  org_currency: string
  is_referred: boolean
  commission_earned: string
  notes: string
  is_active: boolean
  linked_at: string
}

export type PartnerAccessRequestStatus = 'pending' | 'approved' | 'rejected' | 'withdrawn'

export interface PartnerAccessRequest {
  id: string
  status: PartnerAccessRequestStatus
  request_message: string
  rejection_reason: string
  partner_email: string
  partner_firm_name: string
  partner_tier: string
  org_name: string
  organisation: string
  invite_token?: string | null
  invite_token_used: boolean
  reviewed_by_email?: string | null
  reviewed_at?: string | null
  created_at: string
  updated_at: string
}

// ─── Overdue Invoice Alert ────────────────────────────────────────────────────
export interface OverdueInvoiceAlert {
  id: string
  invoice_number: string
  customer_name: string | null
  amount_due: string
  due_date: string
  days_overdue: number
}

// ─── FIRS e-invoicing ────────────────────────────────────────────────────────

/**
 * FirsConfig — per-organisation DigiTax credentials and enrollment state.
 * app_api_key is write-only (never returned); use has_api_key to check.
 */
export interface FirsConfig {
  id: string
  organisation: string
  is_enrolled: boolean
  tin: string
  business_name: string
  /** Write-only on PATCH; never returned in GET responses. */
  app_api_key?: string
  /** True if an encrypted API key has been saved (key itself is never exposed). */
  has_api_key: boolean
  app_base_url: string
  use_sandbox: boolean
  digitax_party_id: string
  enrolled_at: string | null
  last_test_at: string | null
  last_test_ok: boolean | null
  created_at: string
  updated_at: string
}

/** Submission kind discriminator: regular invoice vs. credit note. */
export type SubmissionKind = 'invoice' | 'credit_note'

/** FirsSubmission — one row per DigiTax submission attempt (append-only). */
export interface FirsSubmission {
  id: string
  invoice: string | null       // null for sandbox test rows (is_sandbox_test=true)
  invoice_number: string
  customer_name: string
  submission_ref: string
  transaction_type: 'B2B' | 'B2G' | 'B2C'
  submission_kind: SubmissionKind
  is_sandbox_test: boolean
  status: 'pending' | 'submitted' | 'cleared' | 'reported' | 'failed' | 'bypassed'
  irn: string
  csid: string
  attempt_count: number
  error_detail: string
  submitted_at: string | null
  cleared_at: string | null
  last_attempted_at: string
  created_at: string
}

/** Aggregated FIRS stats returned by GET /einvoicing/stats/. */
export interface FirsStats {
  is_enrolled: boolean
  has_api_key: boolean
  use_sandbox: boolean
  last_test_ok: boolean | null
  last_test_at: string | null
  total: number
  cleared: number
  submitted: number
  pending: number
  failed: number
  bypassed: number
  reported: number
}

/** Phase 7: One sandbox certification test batch run. */
export interface SandboxTestRun {
  id: string
  mode: 'pass' | 'fail'
  outcome: 'running' | 'complete' | 'error'
  target_count: number
  completed_count: number
  error_detail: string
  started_at: string
  finished_at: string | null
  created_at: string
}

/** Phase 7: Cumulative sandbox progress toward 50+50 FIRS requirement. */
export interface SandboxProgress {
  pass_count: number
  fail_count: number
  pending_count: number
  required_passes: number
  required_fails: number
  passes_complete: boolean
  fails_complete: boolean
  certification_ready: boolean
  recent_runs: SandboxTestRun[]
}

/** Phase 7: Single item in the go-live checklist. */
export interface ChecklistItem {
  pass: boolean
  detail: string
}

/** Phase 7: Pre-production readiness checklist returned by go_live_checklist. */
export interface GoLiveChecklist {
  checks: {
    is_enrolled: ChecklistItem
    tin_configured: ChecklistItem
    business_name_configured: ChecklistItem
    api_key_configured: ChecklistItem
    sandbox_passes_complete: ChecklistItem
    sandbox_fails_complete: ChecklistItem
    no_recent_failures: ChecklistItem
    currently_sandbox: ChecklistItem
  }
  all_passed: boolean
  production_ready: boolean
}

// ─── Cash handling (0.4.3): tax customers withheld, cheques, card settlements ────────────────
export interface WithholdingRow {
  id: string
  invoice: string
  invoice_number: string
  customer_name: string
  withheld_on: string
  rate_percent: string
  base_amount: string
  proposed_amount: string
  amount: string
  payer_tin: string
  certificate_reference: string
  certificate_date: string | null
  status: 'outstanding' | 'supported' | 'written_off' | 'reversed'
  status_label: string
  credit_note_outstanding: boolean
  write_off_due_date: string
  can_write_off: boolean
  write_off_reason: string
}

export interface ChequeRow {
  id: string
  invoice: string
  invoice_number: string
  customer_name: string
  /** What the cheque is for (after any tax withheld). */
  amount: string
  gross_amount: string
  wht_amount: string
  cheque_number: string
  received_at: string
  cheque_status: string
}

export interface UnsettledGatewayRow {
  id: string
  invoice_number: string
  customer_name: string
  amount: string
  provider: string
  reference: string
  received_at: string
}

export interface ControlCheck {
  key: string
  label: string
  control: string
  subledger: string
  variance: string
  ok: boolean
  detail: string
}

export interface StockReasonOption {
  code: string
  label: string
  casualty: boolean
}

// ─── Mobile access (phone app levels) ─────────────────────────────────────────
// Mirrors apps/mobile/views.py::_access_json (GET /mobile/access/ and PATCH /mobile/access/<id>/).
export type MobileLevel = 'off' | 'view' | 'full'

export interface MobileAccessMember {
  membership_id: string
  user_id: string
  name: string
  email: string
  role: string
  mobile_level: MobileLevel
  /** False for roles that can never use the phone (employee, partner contact). */
  can_use_phone: boolean
}

// Phone sessions of one person, as the owner or an admin sees them.
// ASSUMED shape (endpoint not yet in apps/mobile): same fields as the person's own list
// (views.py::_session_json) without is_this_phone. No IP address is ever sent.
export interface MobilePhoneSession {
  id: string
  device_name: string
  platform: 'android' | 'ios'
  app_version: string
  signed_in_at: string
  last_used_at: string | null
}
