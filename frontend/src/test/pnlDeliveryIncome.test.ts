import { describe, it, expect } from 'vitest'
import { pnlSalesRows } from '@/lib/pnlRows'

const rev = { gross_sales: '1100.00', sales_excl_vat: '1100.00', returns: '0.00', tax_collected: '82.50', discounts: '0.00' }

describe('P&L sales rows', () => {
  it('shows delivery income as an "of which" line right under Net Sales', () => {
    const rows = pnlSalesRows({ ...rev, delivery_income: '100.00' })
    const labels = rows.map((r) => r[0])
    expect(labels.indexOf('   of which delivery income')).toBe(labels.indexOf('Net Sales') + 1)
    expect(rows[3][1]).toBe('₦100.00')
  })
  it('does not change Net Sales or any other row', () => {
    const withLine = pnlSalesRows({ ...rev, delivery_income: '100.00' }).filter((r) => !/delivery/.test(r[0]))
    expect(withLine).toEqual(pnlSalesRows(rev))
    expect(pnlSalesRows(rev).find((r) => r[0] === 'Net Sales')?.[1]).toBe('₦1,100.00')
  })
  it('leaves the line out when there was no delivery income', () => {
    expect(pnlSalesRows({ ...rev, delivery_income: '0.00' }).some((r) => /delivery/.test(r[0]))).toBe(false)
    expect(pnlSalesRows(rev).some((r) => /delivery/.test(r[0]))).toBe(false)
  })
})
