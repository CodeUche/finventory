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
