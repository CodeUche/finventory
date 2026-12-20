/** Money and date display. Amounts stay as the server's decimal strings (no floating point). */
import { fromKobo, toKobo } from '@/lib/decimalMoney'

export function money(value: string | null | undefined, currency = 'NGN'): string {
  const [whole, kobo] = fromKobo(toKobo(value)).split('.')
  const neg = whole.startsWith('-')
  const digits = (neg ? whole.slice(1) : whole).replace(/\B(?=(\d{3})+(?!\d))/g, ',')
  const symbol = currency === 'NGN' ? '₦' : `${currency} `
  return `${neg ? '-' : ''}${symbol}${digits}.${kobo}`
}

/** "12.0000" -> "12", "2.5000" -> "2.5" */
export function qty(value: string | number | null | undefined): string {
  const s = String(value ?? '0')
  return s.includes('.') ? s.replace(/\.?0+$/, '') : s
}

export function day(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso.length === 10 ? `${iso}T00:00:00` : iso)
  return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })
}

export function todayIso(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

export const initials = (name: string) =>
  name.split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join('').toUpperCase() || '?'
