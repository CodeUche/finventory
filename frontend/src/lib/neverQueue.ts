// Never queued for later replay: account-level actions, and money going BACK to customers
// (void, refund, store-credit top-up / cash-out, approvals). Those need a live answer from the
// server (balances are shared across tills and approvals race), so offline they fail visibly.
export const NEVER_QUEUE_PREFIXES = [
  '/tenancy/', '/subscriptions/', '/platform/', '/audit-log/',
  '/refund_deposit/', '/store-credit/', '/refund-requests/', '/refund-payouts/',
]

export const isNeverQueued = (url: string): boolean =>
  NEVER_QUEUE_PREFIXES.some((p) => url.includes(p)) || /\/sales\/invoices\/[^/]+\/void\//.test(url)
