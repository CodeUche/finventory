import { formatCurrency } from '@/lib/utils'

/** "across 1 client" / "across 3 clients" — and never "undefined" when the portfolio is empty. */
export function clientCountLabel(totals: { client_count?: number } | undefined | null, fallbackCount = 0): string {
  const n = Number(totals?.client_count ?? fallbackCount) || 0
  return `across ${n} ${n === 1 ? 'client' : 'clients'}`
}

/** True when at least one client lets this accountant see sales figures (or there are no clients yet). */
export function anySalesShown(clients: { sales_hidden?: boolean }[]): boolean {
  return clients.length === 0 || clients.some((c) => !c.sales_hidden)
}

export const NET_SALES_LABEL = 'Net sales this month'
export const NET_SALES_NOTE = 'excl. VAT, after returns'
export const OWED_LABEL = 'Customers owe'
export const OWED_NOTE = 'incl. VAT, as of today'
export const MIXED_CURRENCIES = 'Mixed currencies'

export interface PartnerMoneyTotals {
  total_revenue?: number | null
  total_outstanding?: number | null
  /** The one currency the totals are in; null when there is none. */
  currency?: string | null
  mixed_currencies?: boolean
}

/** One client's figure in that client's own currency; a dash when it is not shared with us. */
export function clientMoney(value: number | null | undefined, currency: string | undefined): string {
  return value == null ? '—' : formatCurrency(value, currency || 'NGN')
}

/** A total across clients. Different currencies are never added. */
export function totalMoney(value: number | null | undefined, totals: PartnerMoneyTotals | undefined): string {
  if (totals?.mixed_currencies) return MIXED_CURRENCIES
  return clientMoney(value, totals?.currency ?? undefined)
}

export function notInBooksNote(count: number | null | undefined): string | null {
  if (!count || count < 1) return null
  return `${count} ${count === 1 ? 'sale' : 'sales'} not yet in books`
}

export interface PartnerCsvRow {
  org_name: string
  plan: string
  org_currency?: string
  revenue_this_month: number | null
  outstanding_balance: number | null
  overdue_count: number | null
  sales_not_in_books?: number | null
}

export function csvCell(v: string | number | null | undefined): string {
  let s = v == null ? '' : String(v)
  // A text cell that starts like a formula would run in Excel/Sheets: defuse it with a leading '.
  // Real numbers are left alone (a negative amount is data, not a formula).
  if (typeof v === 'string' && /^[=+\-@\t\r]/.test(s)) s = `'${s}`
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

export function partnerReportCsv(clients: PartnerCsvRow[]): string {
  const header = [
    'Organisation', 'Plan', 'Currency',
    `${NET_SALES_LABEL} (${NET_SALES_NOTE})`, `${OWED_LABEL} (${OWED_NOTE})`,
    'Overdue invoices', 'Sales not yet in books',
  ]
  const rows = clients.map((c) => [
    c.org_name, c.plan, c.org_currency ?? 'NGN',
    c.revenue_this_month, c.outstanding_balance, c.overdue_count, c.sales_not_in_books,
  ])
  return [header, ...rows].map((r) => r.map(csvCell).join(',')).join('\n')
}
