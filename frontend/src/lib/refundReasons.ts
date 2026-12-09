/** Reasons for giving money back, and the plain-words rules the server also enforces. */
export const REFUND_REASONS: { value: string; label: string }[] = [
  { value: 'customer_cancelled', label: 'Customer cancelled' },
  { value: 'wrong_item_or_price', label: 'Wrong item or price' },
  { value: 'duplicate_sale', label: 'Duplicate sale' },
  { value: 'out_of_stock', label: 'Out of stock' },
  { value: 'entered_by_mistake', label: 'Entered by mistake' },
  { value: 'fraud_or_dispute', label: 'Fraud or dispute' },
  { value: 'other', label: 'Other' },
]

export const MIN_NOTE = 10

/** null when fine, otherwise the plain-words problem. Same rule as the server. */
export function reasonError(code: string, note: string, moneyTaken: boolean): string | null {
  if (!REFUND_REASONS.some((r) => r.value === code)) return 'Choose a reason from the list.'
  const n = note.trim()
  if ((code === 'other' || moneyTaken) && n.length < MIN_NOTE) {
    return moneyTaken
      ? 'Write a short note (at least 10 characters) saying why the money is being given back.'
      : 'Write a short note (at least 10 characters) for the reason "Other".'
  }
  if (n.length > 500) return 'Keep the note under 500 characters.'
  return null
}

export interface RefundPayout {
  id: string
  amount: string
  method: string
  status: 'paid' | 'pending' | 'refunded' | 'failed'
  status_label: string
  provider_reference?: string
  done_on?: string | null
  failure_note?: string
}

export interface PendingRefundRequest {
  id: string
  kind: 'void' | 'deposit_refund' | 'credit_cash_out'
  status: string
  amount: string
  reason_code: string
  reason_label: string
  reason_note: string
  requested_by: string | null
  requested_by_name: string | null
  requested_at: string
  expires_at: string
  self_approved: boolean
}

const METHOD_WORDS: Record<string, string> = {
  cash: 'cash', bank_transfer: 'bank transfer', card: 'card', pos: 'card machine',
}
export const methodWords = (m: string) => METHOD_WORDS[m] ?? m.replace(/_/g, ' ')

/** What to show for one refund line. Never "Refunded" for provider money before a person confirmed it. */
export function payoutText(p: Pick<RefundPayout, 'status' | 'method' | 'status_label'>): string {
  if (p.status === 'paid') return 'Paid out in cash'
  if (p.status === 'refunded') return 'Refunded'
  if (p.status === 'failed') return 'Refund failed: still owed to the customer'
  return p.status_label
}

/** Words for a refund that is recorded but not yet confirmed as paid by the provider or bank. */
export const REFUND_PENDING_AT_PROVIDER = 'Refund recorded, pending at provider'

/**
 * What to tell the person after a refund went through. "Refund done" is only true when
 * nothing is still waiting at a provider or bank. Pass the invoice's refund lines when known.
 */
export function refundDoneText(payouts: Pick<RefundPayout, 'status'>[] | null | undefined, done = 'Refund done'): string {
  return (payouts ?? []).some((p) => p.status === 'pending') ? REFUND_PENDING_AT_PROVIDER : done
}

/**
 * Why an invoice cannot be voided, in plain words, or null when the void button makes sense.
 * Same rule as the server: a paid invoice that has gone out to the customer needs a return.
 */
export function voidBlockedHint(inv: { status: string; is_deferred?: boolean; fulfilled_at?: string | null } | null | undefined): string | null {
  if (!inv) return null
  if (inv.status === 'returned') {
    return 'Everything on this invoice has already been returned, so it cannot be voided.'
  }
  const notDeliveredYet = !!inv.is_deferred && !inv.fulfilled_at
  if (inv.status === 'paid' && !notDeliveredYet) {
    return 'A fully paid invoice that was delivered cannot be voided. Use "Process Return / Credit Note" to give the money or goods back.'
  }
  return null
}
