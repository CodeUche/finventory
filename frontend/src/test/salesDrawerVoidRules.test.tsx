/**
 * Invoice drawer money rules from QA: no Void button on a paid, delivered invoice (the server always refuses),
 * the server's real words on a failed void, both drawer and list refetched after a void, and no
 * "Pending fulfillment" badge on a voided invoice.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, cleanup, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import SalesPage from '@/pages/sales/SalesPage'
import { useAuthStore } from '@/store/authStore'
import toast from 'react-hot-toast'

const SLOW = { timeout: 15000 }
let current: Record<string, unknown> = {}
const invoicesCall = vi.fn()
const invoiceCall = vi.fn()
const voidCall = vi.fn()

vi.mock('react-hot-toast', () => ({ default: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))
vi.mock('@/hooks/useReceiptDefaults', () => ({ useReceiptDefaults: () => ({ merchant: 'Test Shop' }) }))
vi.mock('@/hooks/useModuleAccess', () => ({ useModuleAccess: () => ({ canEdit: true, canView: true }) }))
vi.mock('@/hooks/useDataRefresh', () => ({ useDataRefresh: () => undefined }))
vi.mock('@/services/api', async () => {
  const noop = () => Promise.resolve({ data: {} })
  return {
    salesApi: new Proxy({
      invoices: (...a: unknown[]) => { invoicesCall(...a); return Promise.resolve({ data: { results: [current] } }) },
      invoice: (...a: unknown[]) => { invoiceCall(...a); return Promise.resolve({ data: current }) },
      refundSummary: () => Promise.resolve({ data: { pending: 0, failed: 0 } }),
      voidPreview: () => Promise.resolve({ data: { money_received: '0', refund_by_method: {}, stock_lines_returned: 0, needs_approval: false, can_self_approve: true } }),
      void: (...a: unknown[]) => voidCall(...a),
    }, { get: (t, k: string) => (k in t ? (t as never)[k] : noop) }),
    urlToDataUrl: () => Promise.resolve(null),
    bypassNextGets: () => undefined,
  }
})

const invoice = (extra: Record<string, unknown> = {}) => ({
  id: 'i1', invoice_number: 'INV-1', status: 'paid', customer: 'c1', customer_name: 'Ada', payment_method: 'cash',
  issue_date: '2026-12-01', subtotal: '1000.00', discount_amount: '0.00', tax_amount: '75.00', total_amount: '1075.00',
  credit_applied: '0.00', amount_paid: '1075.00', amount_due: '0.00', notes: '', created_at: '2026-12-01T10:00:00Z',
  shipping_amount: '0.0000', shipping_tax_amount: '0.0000', payments: [], refund_payouts: [], refund_status: 'none',
  is_deferred: false, fulfilled_at: null, items: [],
  ...extra,
})

async function openDrawer() {
  cleanup()
  render(<MemoryRouter><SalesPage /></MemoryRouter>)
  fireEvent.click(await screen.findByTitle('View details', {}, SLOW))
  await screen.findByText('Payment', {}, SLOW)     // the drawer is open
}

describe('invoice drawer void rules', () => {
  vi.setConfig({ testTimeout: 40000 })
  beforeEach(() => {
    invoicesCall.mockClear(); invoiceCall.mockClear(); voidCall.mockReset()
    vi.mocked(toast.error).mockClear()
    useAuthStore.setState({ user: { id: 'u1', first_name: 'T', last_name: 'C' }, memberRole: 'owner', organisation: { id: 'o1' } } as never)
  })

  it('a paid, delivered invoice has no Void button and a plain hint pointing to the return', async () => {
    current = invoice()
    await openDrawer()
    expect(screen.queryByRole('button', { name: /Void Invoice/ })).toBeNull()
    expect((await screen.findByTestId('void-blocked-hint')).textContent).toMatch(/Process Return/)
  })

  it('a returned invoice has no Void button and says why', async () => {
    current = invoice({ status: 'returned' })
    await openDrawer()
    expect(screen.queryByRole('button', { name: /Void Invoice/ })).toBeNull()
    expect((await screen.findByTestId('void-blocked-hint')).textContent).toMatch(/already been returned/)
  })

  it('the side panel shows the delivery charge, and the VAT on top of it', async () => {
    current = invoice({ total_amount: '1612.50', shipping_amount: '500.0000', shipping_tax_amount: '37.5000' })
    await openDrawer()
    expect((await screen.findByTestId('panel-delivery')).textContent).toContain('500.00')
    expect(screen.getByTestId('panel-delivery-vat').textContent).toContain('37.50')
  })

  it('no delivery row when there was no delivery', async () => {
    current = invoice()
    await openDrawer()
    expect(screen.queryByTestId('panel-delivery')).toBeNull()
  })

  it('a paid invoice waiting for delivery can still be voided', async () => {
    current = invoice({ is_deferred: true, fulfilled_at: null })
    await openDrawer()
    expect(await screen.findByRole('button', { name: /Void Invoice/ })).toBeTruthy()
    expect(screen.queryByTestId('void-blocked-hint')).toBeNull()
  })

  it('a failed void shows the server words, not a generic message', async () => {
    current = invoice({ status: 'credit', amount_paid: '0.00', amount_due: '1075.00' })
    voidCall.mockRejectedValueOnce({ response: { status: 422, data: { error: 'This invoice has returns against it and cannot be voided.' } } })
    await openDrawer()
    fireEvent.click(await screen.findByRole('button', { name: /Void Invoice/ }))
    fireEvent.change(await screen.findByLabelText('Why?'), { target: { value: 'duplicate_sale' } })
    fireEvent.click(await screen.findByRole('button', { name: /^Void invoice$/ }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('This invoice has returns against it and cannot be voided.'))
  })
})

describe('after a void', () => {
  vi.setConfig({ testTimeout: 40000 })
  it('the list is loaded again so it shows the voided invoice', async () => {
    useAuthStore.setState({ user: { id: 'u1', first_name: 'T', last_name: 'C' }, memberRole: 'owner', organisation: { id: 'o1' } } as never)
    current = invoice({ status: 'credit', amount_paid: '0.00', amount_due: '1075.00' })
    voidCall.mockReset(); voidCall.mockResolvedValue({ data: { outcome: 'voided', refund_payouts: [] } })
    await openDrawer()
    const before = invoicesCall.mock.calls.length
    fireEvent.click(await screen.findByRole('button', { name: /Void Invoice/ }))
    fireEvent.change(await screen.findByLabelText('Why?'), { target: { value: 'duplicate_sale' } })
    fireEvent.click(await screen.findByRole('button', { name: /^Void invoice$/ }))
    await waitFor(() => expect(invoicesCall.mock.calls.length).toBeGreaterThan(before))
    expect(toast.success).toHaveBeenCalledWith('Invoice voided')
  })
})

describe('voided fulfil-later invoice', () => {
  vi.setConfig({ testTimeout: 40000 })
  it('shows no Pending Fulfillment badge', async () => {
    current = invoice({ status: 'voided', is_deferred: true, fulfilled_at: null })
    await openDrawer()
    await screen.findAllByText('voided')
    expect(screen.queryByText('Pending Fulfillment')).toBeNull()
  })
})
