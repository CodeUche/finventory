/**
 * The receipt text for one sale, and the ways to hand it to the customer.
 *
 * Sharing goes through one small interface so a better way can be added without touching the screens:
 *   1. the Capacitor Share plugin, if the app was built with it (it is NOT installed today),
 *   2. the phone's own share sheet (navigator.share), which the Android WebView offers,
 *   3. copy to the clipboard,
 *   4. show the text on screen so it can be selected by hand.
 * A PDF or picture needs a file plugin that is not installed, so the receipt is plain text for now.
 */
import { Capacitor } from '@capacitor/core'
import type { PhoneInvoice } from '@/types/phone'
import { toKobo } from '@/lib/decimalMoney'
import { day, money, qty } from './format'
import { koboText, netKobo } from './saleTotal'

const TAX_LINE: Record<string, string> = {
  submitted: 'Sent to the tax authority, waiting for approval.',
  cleared: 'Approved by the tax authority.',
  reported: 'Approved by the tax authority.',
  bypassed: 'Will be reported to the tax authority in the daily batch.',
}

const oneLine = (v: string | null | undefined) => (v ?? '').replace(/[\r\n]+/g, ' ').trim()

export function receiptText(inv: PhoneInvoice, business: string): string {
  const lines: string[] = [oneLine(business), `Receipt ${inv.invoice_number}`, day(inv.issue_date)]
  if (inv.customer_name) lines.push(`Customer: ${oneLine(inv.customer_name)}`)
  lines.push('')
  for (const item of inv.items) {
    lines.push(`${qty(item.quantity)} x ${oneLine(item.product_name)} @ ${money(item.unit_price)} = ${money(item.line_total)}`)
  }
  lines.push('')
  lines.push(`Before tax: ${money(koboText(netKobo(inv.total_amount, inv.tax_amount)))}`)
  // Only a business that charged VAT shows a VAT line (a business that does not charge it must not look like it did).
  if (toKobo(inv.tax_amount) > BigInt(0)) lines.push(`VAT: ${money(inv.tax_amount)}`)
  lines.push(`Total: ${money(inv.total_amount)}`)
  lines.push(`Paid: ${money(inv.amount_paid)}`)
  if (toKobo(inv.amount_due) > BigInt(0)) lines.push(`Still to pay: ${money(inv.amount_due)}`)
  const tax = inv.firs_status ? TAX_LINE[inv.firs_status] : undefined
  if (tax) lines.push('', tax)
  if (inv.firs_irn && (inv.firs_status === 'cleared' || inv.firs_status === 'reported')) lines.push(`IRN: ${inv.firs_irn}`)
  lines.push('', 'Thank you.')
  return lines.join('\n')
}

export type ShareResult = 'shared' | 'copied' | 'show' | 'cancelled'

export interface Sharer {
  name: string
  available: () => boolean
  share: (title: string, text: string) => Promise<ShareResult>
}

interface SharePlugin { share: (o: { title: string; text: string; dialogTitle?: string }) => Promise<unknown> }

const isCancel = (e: unknown) => e instanceof DOMException && e.name === 'AbortError'

export const CLIPBOARD_MS = 60_000

/** About a minute after copying, wipe the receipt from the clipboard unless the person has copied something else. */
export function clearClipboardLater(text: string, ms = CLIPBOARD_MS): void {
  setTimeout(() => {
    void (async () => {
      try {
        let current: string | null = null
        try { current = await navigator.clipboard.readText() } catch { current = null }   // not readable: clear anyway
        if (current === null || current === text) await navigator.clipboard.writeText('')
      } catch {
        // Nothing more can be done.
      }
    })()
  }, ms)
}

export const SHARERS: Sharer[] = [
  {
    name: 'capacitor-share',
    available: () => Capacitor.isPluginAvailable('Share'),
    share: async (title, text) => {
      // The plugin is not in this build's dependencies, so its type is not known here; it is only used when registered.
      const plugin = (Capacitor as unknown as { Plugins: Record<string, SharePlugin | undefined> }).Plugins.Share
      if (!plugin) return 'show'
      try {
        await plugin.share({ title, text, dialogTitle: 'Share receipt' })
        return 'shared'
      } catch {
        return 'cancelled'
      }
    },
  },
  {
    name: 'web-share',
    available: () => typeof navigator !== 'undefined' && typeof navigator.share === 'function',
    share: async (title, text) => {
      try {
        await navigator.share({ title, text })
        return 'shared'
      } catch (e) {
        return isCancel(e) ? 'cancelled' : 'show'
      }
    },
  },
  {
    name: 'clipboard',
    available: () => typeof navigator !== 'undefined' && !!navigator.clipboard?.writeText,
    share: async (_title, text) => {
      try {
        await navigator.clipboard.writeText(text)
        clearClipboardLater(text)
        return 'copied'
      } catch {
        return 'show'
      }
    },
  },
]

export async function shareReceipt(title: string, text: string, sharers: Sharer[] = SHARERS): Promise<ShareResult> {
  for (const s of sharers) {
    if (!s.available()) continue
    const result = await s.share(title, text)
    if (result !== 'show') return result
  }
  return 'show'
}
