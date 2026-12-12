import { describe, it, expect } from 'vitest'
import { clientMoney, notInBooksNote, partnerReportCsv, totalMoney } from '@/lib/partnerDashboard'

describe('partner money figures', () => {
  it("shows each client in that client's own currency, negatives included", () => {
    expect(clientMoney(537.5, 'NGN')).toBe('₦537.50')
    expect(clientMoney(-500, 'USD')).toBe('-$500.00')
    expect(clientMoney(null, 'NGN')).toBe('—')
  })

  it('never shows a total for mixed currencies', () => {
    expect(totalMoney(null, { mixed_currencies: true, currency: null })).toBe('Mixed currencies')
    expect(totalMoney(2150, { mixed_currencies: false, currency: 'NGN' })).toBe('₦2,150.00')
    expect(totalMoney(null, { mixed_currencies: false, currency: null })).toBe('—')
  })

  it('names sales that are not in the books only when there are any', () => {
    expect(notInBooksNote(0)).toBeNull()
    expect(notInBooksNote(null)).toBeNull()
    expect(notInBooksNote(1)).toBe('1 sale not yet in books')
    expect(notInBooksNote(3)).toBe('3 sales not yet in books')
  })

  it('puts the currency in its own CSV column instead of a naira sign in the headings', () => {
    const csv = partnerReportCsv([{
      org_name: 'Ada, Ltd', plan: 'Growth', org_currency: 'USD', revenue_this_month: -500,
      outstanding_balance: 0, overdue_count: 0, sales_not_in_books: 2,
    }])
    const [header, row] = csv.split('\n')
    expect(header).toBe('Organisation,Plan,Currency,"Net sales this month (excl. VAT, after returns)",'
      + '"Customers owe (incl. VAT, as of today)",Overdue invoices,Sales not yet in books')
    expect(row).toBe('"Ada, Ltd",Growth,USD,-500,0,0,2')
  })
})
