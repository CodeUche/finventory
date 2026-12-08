/**
 * After a return the open invoice drawer and the list must show the new state without a manual reload: both are
 * fetched again, skipping the API cache (the same approach as after a refund or void).
 */
import { describe, it, expect, vi } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import SalesPage from '@/pages/sales/SalesPage'
import { useAuthStore } from '@/store/authStore'

const calls: string[] = []
let returned = false

const invoice = () => ({
  id: 'i1', invoice_number: 'INV-1', status: returned ? 'returned' : 'paid', customer: 'c1', customer_name: 'Ada',
  payment_method: 'cash', issue_date: '2026-12-01', subtotal: '1000.00', discount_amount: '0.00', tax_amount: '75.00',
  total_amount: '1075.00', credit_applied: '0.00', amount_paid: '1075.00', amount_due: '0.00', notes: '',
  created_at: '2026-12-01T10:00:00Z', shipping_amount: '0.0000', shipping_tax_amount: '0.0000', refund_payouts: [],
  payments: returned ? [{ id: 'p2', amount: '-1075.0000', method: 'cash', received_at: '2026-12-02T10:00:00Z' }] : [],
  refund_status: 'none',
  items: [{ id: 's1', product: 'p1', product_name: 'Goods', product_sku: 'G1', quantity: '1.00',
    quantity_returned: returned ? '1.00' : '0.00', unit_price: '1000.0000', line_total: '1075.0000', tax_amount: '75.0000' }],
})

vi.mock('@/services/api', async () => {
  const noop = () => Promise.resolve({ data: {} })
  return {
    salesApi: new Proxy({
      invoices: () => { calls.push('list'); return Promise.resolve({ data: { results: [invoice()] } }) },
      invoice: () => { calls.push('detail'); return Promise.resolve({ data: invoice() }) },
      refundSummary: () => Promise.resolve({ data: { pending: 0, failed: 0 } }),
      processReturn: () => { returned = true; calls.push('return'); return Promise.resolve({ data: {} }) },
    }, { get: (t, k: string) => (k in t ? (t as never)[k] : noop) }),
    urlToDataUrl: () => Promise.resolve(null),
    bypassNextGets: () => { calls.push('bypass') },
  }
})
vi.mock('react-hot-toast', () => ({ default: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))
vi.mock('@/hooks/useReceiptDefaults', () => ({ useReceiptDefaults: () => ({ merchant: 'Test Shop' }) }))
vi.mock('@/hooks/useModuleAccess', () => ({ useModuleAccess: () => ({ canEdit: true, canView: true }) }))
vi.mock('@/hooks/useDataRefresh', () => ({ useDataRefresh: () => undefined }))

describe('after a return', () => {
  it('fetches the open invoice and the list again, past the cache', { timeout: 20000 }, async () => {
    useAuthStore.setState({ user: { id: 'u1', first_name: 'T', last_name: 'C' }, memberRole: 'owner', organisation: { id: 'o1' } } as never)
    render(<MemoryRouter><SalesPage /></MemoryRouter>)
    fireEvent.click(await screen.findByTitle('View details'))
    const open = await screen.findByRole('button', { name: /Process Return \/ Credit Note/ })
    await waitFor(() => expect((open as HTMLButtonElement).disabled).toBe(false))
    fireEvent.click(open)
    await screen.findByText('Credit Note for INV-1')
    calls.length = 0
    fireEvent.click(screen.getByRole('button', { name: /^Process Return$/ }))
    await waitFor(() => expect(calls).toContain('list'))
    expect(calls.indexOf('bypass')).toBeGreaterThan(calls.indexOf('return'))
    expect(calls.indexOf('detail')).toBeGreaterThan(calls.indexOf('bypass'))
    expect(calls.indexOf('list')).toBeGreaterThan(calls.indexOf('bypass'))
    // the drawer stays open on the fresh invoice: nothing is left to return
    await waitFor(() => expect(screen.queryByText('Credit Note for INV-1')).toBeNull())
    await waitFor(() => expect(screen.queryByRole('button', { name: /Process Return \/ Credit Note/ })).toBeNull())
    expect(screen.getAllByText(/returned/i).length).toBeGreaterThan(0)
  })
})
