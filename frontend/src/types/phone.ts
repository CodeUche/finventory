/** Payload shapes the phone app reads that are not covered by ./index. */
import type { Invoice, Product } from './index'

/** GET /reports/sales/ (the server sends these amounts as numbers). */
export interface SalesPeriodRow {
  period: string
  total_revenue: number
  invoice_count: number
}

/** GET /reports/ar-aging/ */
export interface ArAging {
  as_of: string
  total_outstanding: number
}

/** ProductListSerializer / ProductSerializer add the stock total to Product. */
export type PhoneProduct = Product & { total_stock?: number; description?: string }

export type PhoneInvoice = Invoice & { warehouse: string | null }

/** The reply to POST /sales/invoices/<id>/pay/ on the phone (the server trims it to these fields). */
export interface PhonePaymentReply {
  id: string
  amount: string
  method: string
  reference: string
  received_at: string
  invoice_amount_paid: string
  invoice_amount_due: string
  invoice_status: string
}
