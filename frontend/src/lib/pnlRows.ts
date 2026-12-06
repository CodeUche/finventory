import { formatCurrency } from '@/lib/utils'

export interface PnlRevenue {
  gross_sales: string
  sales_excl_vat?: string
  returns?: string
  /** Part of net sales (already inside gross_sales), the delivery charge before its VAT. */
  delivery_income?: string
  tax_collected: string
  discounts: string
}

/** True when a decimal string holds any non-zero digit. No arithmetic on the money. */
const hasAmount = (v: string | undefined | null) => !!v && /[1-9]/.test(v)

/**
 * The sales block of the Profit & Loss table. Delivery income is shown as an "of which" line under
 * Net Sales: it is already counted inside Net Sales, so nothing is added to any total.
 */
export function pnlSalesRows(rev: PnlRevenue): string[][] {
  return [
    ['Sales (excl. VAT)', formatCurrency(rev.sales_excl_vat ?? rev.gross_sales)],
    ['Less: Returns', formatCurrency(rev.returns ?? '0')],
    ['Net Sales', formatCurrency(rev.gross_sales)],
    ...(hasAmount(rev.delivery_income) ? [['   of which delivery income', formatCurrency(rev.delivery_income as string)]] : []),
    ['VAT Collected (owed, not income)', formatCurrency(rev.tax_collected)],
    ['Discounts Given', formatCurrency(rev.discounts)],
  ]
}
