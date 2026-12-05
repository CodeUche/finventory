/**
 * Return screen: "Refund the delivery charge too?"
 *
 * A return of goods keeps the delivery charge and its VAT (the delivery was done). The cashier can choose to hand
 * the delivery back too (we were at fault, or the order never went out); only then is `refund_delivery: true`
 * sent, and the server reverses the delivery income and the VAT on it. No delivery charge on the invoice, no choice.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, cleanup, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import SalesPage from '@/pages/sales/SalesPage'
import { useAuthStore } from '@/store/authStore'

const processReturn = vi.fn()
let invoiceDetail: Record<string, unknown> = {}

vi.mock('@/services/api', async () => {
  const noop = () => Promise.resolve({ data: {} })
  return {
    salesApi: new Proxy({
      invoices: () => Promise.resolve({ data: { results: [invoiceDetail] } }),
      invoice: () => Promise.resolve({ data: invoiceDetail }),
      refundSummary: () => Promise.resolve({ data: { pending: 0, failed: 0 } }),
      processReturn: (...a: unknown[]) => processReturn(...a),
    }, { get: (t, k: string) => (k in t ? (t as never)[k] : noop) }),
    urlToDataUrl: () => Promise.resolve(null),
    bypassNextGets: () => undefined,
  }
})
vi.mock('react-hot-toast', () => ({ default: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))
vi.mock('@/hooks/useReceiptDefaults', () => ({ useReceiptDefaults: () => ({ merchant: 'Test Shop' }) }))
vi.mock('@/hooks/useModuleAccess', () => ({ useModuleAccess: () => ({ canEdit: true, canView: true }) }))
vi.mock('@/hooks/useDataRefresh', () => ({ useDataRefresh: () => undefined }))

const invoice = (extra: Record<string, unknown> = {}) => ({
  id: 'i1', invoice_number: 'INV-1', status: 'paid', customer: 'c1', customer_name: 'Ada', payment_method: 'cash',
  issue_date: '2026-12-01', subtotal: '1000.00', discount_amount: '0.00', tax_amount: '82.50', total_amount: '1182.50',
  credit_applied: '0.00', amount_paid: '1182.50', amount_due: '0.00', notes: '', created_at: '2026-12-01T10:00:00Z',
  shipping_amount: '100.0000', shipping_tax_amount: '7.5000', payments: [], refund_payouts: [], refund_status: 'none',
  items: [{ id: 's1', product: 'p1', product_name: 'Taxed goods', product_sku: 'T1', quantity: '1.00',
    quantity_returned: '0.00', unit_price: '1000.0000', line_total: '1075.0000', tax_amount: '75.0000' }],
  ...extra,
})

async function openReturn() {
  cleanup()
  processReturn.mockReset()
  processReturn.mockResolvedValue({ data: {} })
  render(<MemoryRouter><SalesPage /></MemoryRouter>)
  fireEvent.click(await screen.findByTitle('View details'))
  const open = await screen.findByRole('button', { name: /Process Return \/ Credit Note/ })
  await waitFor(() => expect((open as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(open)
  await screen.findByText('Credit Note for INV-1')
}

describe('Process Return: refund the delivery charge too?', () => {
  beforeEach(() => {
    useAuthStore.setState({ user: { id: 'u1', first_name: 'T', last_name: 'C' }, memberRole: 'owner', organisation: { id: 'o1' } } as never)
  })

  it('is off by default and the return sends no refund_delivery', async () => {
    invoiceDetail = invoice()
    await openReturn()
    const box = screen.getByLabelText('Refund the delivery charge too?') as HTMLInputElement
    expect(box.checked).toBe(false)
    expect(screen.getByTestId('return-delivery-hint').textContent).toContain('Leave this off when the goods come back')
    fireEvent.click(screen.getByRole('button', { name: /^Process Return$/ }))
    await waitFor(() => expect(processReturn).toHaveBeenCalledTimes(1))
    expect(processReturn.mock.calls[0][1].refund_delivery).toBeUndefined()
  })

  it('when ticked it says how much goes back, including the VAT on the delivery, and sends refund_delivery: true', async () => {
    invoiceDetail = invoice()
    await openReturn()
    fireEvent.click(screen.getByLabelText('Refund the delivery charge too?'))
    expect(screen.getByTestId('return-delivery-hint').textContent).toBe(
      '₦107.50 goes back with the goods, including ₦7.50 VAT on the delivery.')
    fireEvent.click(screen.getByRole('button', { name: /^Process Return$/ }))
    await waitFor(() => expect(processReturn).toHaveBeenCalledTimes(1))
    expect(processReturn.mock.calls[0][1].refund_delivery).toBe(true)
  })

  it('an invoice with no delivery charge offers no such choice', async () => {
    invoiceDetail = invoice({ shipping_amount: '0.0000', shipping_tax_amount: '0.0000' })
    await openReturn()
    expect(screen.queryByLabelText('Refund the delivery charge too?')).toBeNull()
  })

  it('an invoice raised before delivery carried VAT: the choice gives back the charge with no VAT in the hint', async () => {
    invoiceDetail = invoice({ shipping_tax_amount: '0.0000' })
    await openReturn()
    fireEvent.click(screen.getByLabelText('Refund the delivery charge too?'))
    expect(screen.getByTestId('return-delivery-hint').textContent).toBe('₦100.00 goes back with the goods.')
  })
})
