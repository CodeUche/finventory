/**
 * Shared Paystack inline-checkout loader — single source of truth so the
 * billing/checkout pages that trigger a Paystack payment (BillingPage,
 * IntegrationsPage, ConnectorsPage) don't each carry their own copy of the
 * script-injection + PaystackPop typing.
 */

declare global {
  interface Window {
    PaystackPop: {
      setup(opts: {
        key: string
        email: string
        amount: number
        ref: string
        accessCode?: string
        currency?: string
        onClose: () => void
        callback: (response: { reference: string }) => void
      }): { openIframe(): void }
    }
  }
}

let scriptPromise: Promise<void> | null = null

export function loadPaystackScript(): Promise<void> {
  if (typeof window === 'undefined') return Promise.reject(new Error('No window'))
  if (window.PaystackPop) return Promise.resolve()
  if (scriptPromise) return scriptPromise
  scriptPromise = new Promise<void>((resolve, reject) => {
    const fail = () => {
      // Allow a later click to try again instead of hanging on a dead promise.
      scriptPromise = null
      document.getElementById('paystack-inline-js')?.remove()
      reject(new Error('Failed to load Paystack script'))
    }
    const existing = document.getElementById('paystack-inline-js')
    if (existing) {
      existing.addEventListener('load', () => resolve())
      existing.addEventListener('error', fail)
      return
    }
    const script = document.createElement('script')
    script.id = 'paystack-inline-js'
    script.src = 'https://js.paystack.co/v1/inline.js'
    script.async = true
    script.onload = () => resolve()
    script.onerror = fail
    document.head.appendChild(script)
  })
  return scriptPromise
}

/** Start downloading the Paystack script before the user clicks, so the
 *  checkout opens as soon as the server answers. Safe to call repeatedly;
 *  a failure here is silent (the click path loads it again and reports). */
export function preloadPaystackScript(): void {
  loadPaystackScript().catch(() => { /* retried on click */ })
}

export type PaymentConflictCode = 'payment_in_progress' | 'payment_already_completed'

/** The server's machine-readable reason when an earlier payment for the same
 *  purchase is still in flight or has already gone through. */
export function paymentConflictCode(err: unknown): PaymentConflictCode | null {
  const code = (err as { response?: { data?: { code?: string } } })?.response?.data?.code
  return code === 'payment_in_progress' || code === 'payment_already_completed' ? code : null
}
