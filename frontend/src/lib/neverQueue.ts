// Never queued for later replay: account-level actions, and money going BACK to customers
// (void, refund, store-credit top-up / cash-out, approvals). Those need a live answer from the
// server (balances are shared across tills and approvals race), so offline they fail visibly.
export const NEVER_QUEUE_PREFIXES = [
  '/tenancy/', '/subscriptions/', '/platform/', '/audit-log/',
  '/refund_deposit/', '/store-credit/', '/refund-requests/', '/refund-payouts/',
]

// Requests where the point is the server's answer (a calculation, a lookup, an AI reply). Nothing
// is saved, so there is nothing to queue, and a made-up offline answer breaks the screen.
const ANSWER_ONLY =
  /\/ai\/|\/(auto_match|ai_reconcile|calculate_income_tax|vat_report|vat-preview|wht-preview|resolve_account|suggest-mapping|test_connection|export-bulk|get_or_create_direct)\//

export const isNeverQueued = (url: string): boolean =>
  NEVER_QUEUE_PREFIXES.some((p) => url.includes(p)) || /\/sales\/invoices\/[^/]+\/void\//.test(url) ||
  ANSWER_ONLY.test(url)
