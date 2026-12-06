/**
 * WP-A customer money: void / refund reasons, the approval panel, refund states, store credit top-up,
 * receipts and the offline rules. The API is mocked; nothing here talks to a server.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'

const salesApi = vi.hoisted(() => ({
  refundInfo: vi.fn(),
  approveRefund: vi.fn(),
  rejectRefund: vi.fn(),
  markRefundDone: vi.fn(),
  markRefundFailed: vi.fn(),
  refundDeposit: vi.fn(),
  invoice: vi.fn(),
}))
const customerApi = vi.hoisted(() => ({
  storeCredit: vi.fn(),
  topUp: vi.fn(),
  cashOutCredit: vi.fn(),
}))
vi.mock('@/services/api', () => ({ salesApi, customerApi, hasMutationInFlight: () => false, hasMutationInFlightNow: () => false }))
const dialogs = vi.hoisted(() => ({ confirmDialog: vi.fn(), promptDialog: vi.fn(), alertDialog: vi.fn() }))
vi.mock('@/lib/dialog', () => dialogs)
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }))

import InvoiceRefundPanel from '@/components/refunds/InvoiceRefundPanel'
import RefundReasonDialog from '@/components/refunds/RefundReasonDialog'
import StoreCreditPanel, { topUpError } from '@/components/StoreCreditPanel'
import { reasonError, payoutText, REFUND_REASONS } from '@/lib/refundReasons'
import { buildStoreCreditReceiptHtml, type StoreCreditReceipt } from '@/lib/storeCreditReceipt'
import { newIdempotencyKey } from '@/lib/idempotency'
import { isNeverQueued } from '@/lib/neverQueue'

const setOnline = (v: boolean) => Object.defineProperty(window.navigator, 'onLine', { value: v, configurable: true })

beforeEach(() => {
  setOnline(true)
  Object.values(salesApi).forEach((f) => f.mockReset())
  Object.values(customerApi).forEach((f) => f.mockReset())
  dialogs.confirmDialog.mockResolvedValue(true)
  salesApi.refundInfo.mockResolvedValue({ data: { cap: '0', held_by_method: {} } })
})
afterEach(() => cleanup())

describe('reason rules (same as the server)', () => {
  it('needs a reason from the list', () => {
    expect(reasonError('', '', false)).toMatch(/Choose a reason/)
    expect(reasonError('nonsense', 'x'.repeat(20), true)).toMatch(/Choose a reason/)
    expect(REFUND_REASONS.map((r) => r.value)).toContain('other')
  })
  it('money taken needs a 10 character note; Other always does; an unpaid void does not', () => {
    expect(reasonError('customer_cancelled', 'too short', true)).toMatch(/at least 10/)
    expect(reasonError('customer_cancelled', 'Customer changed mind', true)).toBeNull()
    expect(reasonError('other', 'short', false)).toMatch(/at least 10/)
    expect(reasonError('duplicate_sale', '', false)).toBeNull()
  })
})

describe('RefundReasonDialog', () => {
  it('blocks a save without a reason, then sends the code and note', () => {
    const onSubmit = vi.fn()
    render(<RefundReasonDialog title="Void INV-1?" moneyTaken confirmText="Ask for approval" onSubmit={onSubmit} onClose={() => {}} />)
    fireEvent.click(screen.getByText('Ask for approval'))
    expect(onSubmit).not.toHaveBeenCalled()
    expect(screen.getByRole('alert').textContent).toMatch(/Choose a reason/)
    fireEvent.change(screen.getByLabelText('Why?'), { target: { value: 'customer_cancelled' } })
    fireEvent.change(screen.getByLabelText(/Note/), { target: { value: 'Customer changed their mind' } })
    fireEvent.click(screen.getByText('Ask for approval'))
    expect(onSubmit).toHaveBeenCalledWith({ reason_code: 'customer_cancelled', reason_note: 'Customer changed their mind' })
  })
  it('offline: says so and does not send', () => {
    const onSubmit = vi.fn()
    render(<RefundReasonDialog title="Void?" moneyTaken={false} confirmText="Void invoice" offline onSubmit={onSubmit} onClose={() => {}} />)
    expect(screen.getByText(/Connect to the internet/)).toBeTruthy()
    expect((screen.getByText('Void invoice') as HTMLButtonElement).disabled).toBe(true)
  })
})

const baseInvoice = { id: 'inv1', status: 'partially_paid' }
const pendingReq = {
  id: 'r1', kind: 'void' as const, status: 'pending', amount: '500', reason_code: 'customer_cancelled',
  reason_label: 'Customer cancelled', reason_note: 'Changed their mind', requested_by: 'cashier-1',
  requested_by_name: 'Ada Cashier', requested_at: '2026-11-25T10:00:00Z', expires_at: '2026-12-02T10:00:00Z', self_approved: false,
}

describe('InvoiceRefundPanel', () => {
  it('a manager sees who asked and why, and can approve; the invoice is locked meanwhile', async () => {
    salesApi.approveRefund.mockResolvedValue({ data: {} })
    const onChanged = vi.fn()
    render(<InvoiceRefundPanel invoice={{ ...baseInvoice, pending_refund_request: pendingReq }} canDecide isOwner={false} userId="mgr-1" canEdit onChanged={onChanged} />)
    expect(screen.getByText('Void waiting for approval')).toBeTruthy()
    expect(screen.getByText(/Ada Cashier/)).toBeTruthy()
    expect(screen.getByText(/cannot be edited, paid, delivered or returned/)).toBeTruthy()
    fireEvent.click(screen.getByText('Approve void'))
    await waitFor(() => expect(salesApi.approveRefund).toHaveBeenCalled())
    expect(dialogs.confirmDialog).toHaveBeenCalled()      // an in-app dialog, never a native box
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
  })

  it('the person who asked cannot approve their own (unless owner) but can withdraw', () => {
    render(<InvoiceRefundPanel invoice={{ ...baseInvoice, pending_refund_request: { ...pendingReq, requested_by: 'mgr-1' } }} canDecide isOwner={false} userId="mgr-1" canEdit onChanged={() => {}} />)
    expect(screen.queryByText('Approve void')).toBeNull()
    expect(screen.getByText(/someone else has to approve it/)).toBeTruthy()
    expect(screen.getByText('Withdraw my request')).toBeTruthy()
  })

  it('the owner can approve their own request', () => {
    render(<InvoiceRefundPanel invoice={{ ...baseInvoice, pending_refund_request: { ...pendingReq, requested_by: 'own-1' } }} canDecide isOwner userId="own-1" canEdit onChanged={() => {}} />)
    expect(screen.getByText('Approve void')).toBeTruthy()
  })

  it('a cashier sees the request but no approve or reject buttons', () => {
    render(<InvoiceRefundPanel invoice={{ ...baseInvoice, pending_refund_request: pendingReq }} canDecide={false} isOwner={false} userId="cashier-2" canEdit onChanged={() => {}} />)
    expect(screen.queryByText('Approve void')).toBeNull()
    expect(screen.queryByText('Reject')).toBeNull()
  })

  it('rejecting asks for a reason in an in-app prompt', async () => {
    dialogs.promptDialog.mockResolvedValue('Goods already collected')
    salesApi.rejectRefund.mockResolvedValue({ data: {} })
    render(<InvoiceRefundPanel invoice={{ ...baseInvoice, pending_refund_request: pendingReq }} canDecide isOwner={false} userId="mgr-1" canEdit onChanged={() => {}} />)
    fireEvent.click(screen.getByText('Reject'))
    await waitFor(() => expect(salesApi.rejectRefund).toHaveBeenCalledWith('r1', 'Goods already collected'))
  })

  it('offline: approve and reject are disabled and the plain message shows', () => {
    setOnline(false)
    render(<InvoiceRefundPanel invoice={{ ...baseInvoice, pending_refund_request: pendingReq }} canDecide isOwner={false} userId="mgr-1" canEdit onChanged={() => {}} />)
    expect((screen.getByText('Approve void') as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByText('Reject') as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByText(/Connect to the internet/)).toBeTruthy()
  })

  it('provider money says "Refund pending at provider", never "Refunded", until confirmed', async () => {
    salesApi.markRefundDone.mockResolvedValue({ data: {} })
    const payout = { id: 'p1', amount: '500', method: 'card', status: 'pending' as const, status_label: 'Refund pending at provider' }
    render(<InvoiceRefundPanel invoice={{ id: 'inv1', status: 'voided', refund_payouts: [payout] }} canDecide isOwner={false} userId="m" canEdit onChanged={() => {}} />)
    expect(screen.getByText(/Refund pending at provider/)).toBeTruthy()
    expect(screen.queryByText(/^Refunded/)).toBeNull()
    fireEvent.click(screen.getByText('Mark refund done'))
    fireEvent.change(screen.getByLabelText('Provider or bank reference'), { target: { value: 'PSK-1' } })
    fireEvent.click(screen.getByText('Mark done'))
    await waitFor(() => expect(salesApi.markRefundDone).toHaveBeenCalled())
    expect(salesApi.markRefundDone.mock.calls[0][0]).toBe('p1')
    expect(salesApi.markRefundDone.mock.calls[0][1].provider_reference).toBe('PSK-1')
  })

  it('a failed refund keeps saying it is still owed', () => {
    const payout = { id: 'p1', amount: '500', method: 'card', status: 'failed' as const, status_label: 'Refund failed' }
    render(<InvoiceRefundPanel invoice={{ id: 'inv1', status: 'voided', refund_payouts: [payout] }} canDecide isOwner={false} userId="m" canEdit onChanged={() => {}} />)
    expect(screen.getByText(/still owed to the customer/)).toBeTruthy()
    expect(payoutText({ status: 'refunded', method: 'card', status_label: '' })).toBe('Refunded')
  })

  it('shows "Refund part of the money" only when something can be given back', async () => {
    salesApi.refundInfo.mockResolvedValue({ data: { cap: '500.00', held_by_method: { cash: '500.00' } } })
    render(<InvoiceRefundPanel invoice={baseInvoice} canDecide={false} isOwner={false} userId="c" canEdit onChanged={() => {}} />)
    expect(await screen.findByText('Refund part of the money')).toBeTruthy()
  })
})

describe('StoreCreditPanel', () => {
  const movement = { id: 'm1', kind: 'topup', kind_label: 'Top-up', amount: '5000.00', balance_after: '5000.00', date: '2026-11-25', receipt_number: 'SC-0001', invoice_number: '', source_ref: '', recorded_by: 'Ada' }

  it('shows the balance and the history tab', async () => {
    customerApi.storeCredit.mockResolvedValue({ data: { balance: '5000.00', movements: [movement] } })
    render(<StoreCreditPanel customerId="c1" customerName="Ada Stores" canTopUp canDecide={false} />)
    await waitFor(() => expect(screen.getByTestId('store-credit-balance').textContent).toMatch(/5,000/))
    fireEvent.click(screen.getByText('Store credit history'))
    expect(screen.getByText('SC-0001', { exact: false })).toBeTruthy()
  })

  it('top-up: blocks a bank payment without a reference, then saves with one idempotency key and shows the receipt', async () => {
    customerApi.storeCredit.mockResolvedValue({ data: { balance: '0.00', movements: [] } })
    customerApi.topUp.mockResolvedValue({ data: { movement, receipt: { receipt_number: 'SC-0001', customer_name: 'Ada Stores', amount: '5000.00', method: 'bank_transfer', balance_after: '5000.00', date: '2026-11-25', business_name: 'Shop' } } })
    render(<StoreCreditPanel customerId="c1" customerName="Ada Stores" canTopUp canDecide={false} />)
    fireEvent.click(await screen.findByText('Add store credit'))
    fireEvent.change(screen.getByPlaceholderText('0.00'), { target: { value: '5000' } })
    fireEvent.change(screen.getByLabelText('Paid by'), { target: { value: 'bank_transfer' } })
    fireEvent.click(screen.getByText('Save and print receipt'))
    expect(customerApi.topUp).not.toHaveBeenCalled()
    expect(screen.getByRole('alert').textContent).toMatch(/reference/)
    fireEvent.change(screen.getByLabelText(/Reference/), { target: { value: 'TRF-77' } })
    fireEvent.click(screen.getByText('Save and print receipt'))
    await waitFor(() => expect(customerApi.topUp).toHaveBeenCalledTimes(1))
    const [id, body, key] = customerApi.topUp.mock.calls[0]
    expect(id).toBe('c1')
    expect(body).toMatchObject({ amount: '5000', method: 'bank_transfer', reference: 'TRF-77' })
    expect(typeof key).toBe('string')
    expect(await screen.findByText(/Store credit receipt SC-0001/)).toBeTruthy()
    expect(screen.getByText('Print A4')).toBeTruthy()
    expect(screen.getByText('Print 80mm')).toBeTruthy()
  })

  it('offline: the Add store credit button is disabled with a plain message', async () => {
    setOnline(false)
    customerApi.storeCredit.mockResolvedValue({ data: { balance: '0.00', movements: [] } })
    render(<StoreCreditPanel customerId="c1" customerName="Ada Stores" canTopUp canDecide={false} />)
    const btn = (await screen.findByText('Add store credit')).closest('button') as HTMLButtonElement
    expect(btn.disabled).toBe(true)
    expect(screen.getByText(/Connect to the internet/)).toBeTruthy()
  })

  it('without customer write access there is no top-up button', async () => {
    customerApi.storeCredit.mockResolvedValue({ data: { balance: '10.00', movements: [] } })
    render(<StoreCreditPanel customerId="c1" customerName="Ada Stores" canTopUp={false} canDecide={false} />)
    await screen.findByTestId('store-credit-balance')
    expect(screen.queryByText('Add store credit')).toBeNull()
  })

  it('topUpError follows the server rules', () => {
    const today = new Date().toISOString().split('T')[0]
    expect(topUpError('', 'cash', '', today)).toMatch(/more than zero/)
    expect(topUpError('0', 'cash', '', today)).toMatch(/more than zero/)
    expect(topUpError('100', 'card', ' ', today)).toMatch(/reference/)
    expect(topUpError('100', 'voucher', '', today)).toMatch(/how the customer paid/)
    expect(topUpError('100', 'cash', '', '2999-01-01')).toMatch(/future/)
    expect(topUpError('1,000.50', 'cash', '', today)).toBeNull()
  })
})

describe('receipt and keys', () => {
  const r: StoreCreditReceipt = {
    receipt_number: 'SC-0007', date: '2026-11-25', business_name: 'Ada & Sons', customer_name: 'Ada <Stores>',
    amount: '5000.00', method: 'bank_transfer', reference: 'TRF-1', balance_after: '7000.00', recorded_by: 'Chi',
  }
  it('A4 and 80mm pages carry the number, amount, balance and escape names', () => {
    const a4 = buildStoreCreditReceiptHtml(r, 'a4')
    const roll = buildStoreCreditReceiptHtml(r, '80mm')
    for (const html of [a4, roll]) {
      expect(html).toContain('SC-0007')
      expect(html).toContain('NGN 5,000.00')
      expect(html).toContain('NGN 7,000.00')
      expect(html).toContain('Ada &lt;Stores&gt;')
      expect(html).toContain('Ada &amp; Sons')
      expect(html).toContain('Bank transfer')
    }
    expect(a4).toContain('size:A4')
    expect(roll).toContain('size:80mm auto')
  })
  it('keys are unique per attempt', () => {
    expect(newIdempotencyKey()).not.toBe(newIdempotencyKey())
  })
  it('money going back to customers is never queued offline; the bills void still can be', () => {
    expect(isNeverQueued('/sales/invoices/abc/void/')).toBe(true)
    expect(isNeverQueued('/customers/abc/store-credit/topups/')).toBe(true)
    expect(isNeverQueued('/sales/refund-requests/abc/approve/')).toBe(true)
    expect(isNeverQueued('/sales/invoices/abc/refund_deposit/')).toBe(true)
    expect(isNeverQueued('/bills/abc/void/')).toBe(false)
    expect(isNeverQueued('/sales/invoices/')).toBe(false)
  })
})


describe('refund wording while the provider has not paid yet', () => {
  it('an approved gateway refund says it is recorded and pending, not done', async () => {
    const toast = (await import('react-hot-toast')).default as unknown as { success: ReturnType<typeof vi.fn> }
    toast.success.mockClear()
    salesApi.approveRefund.mockResolvedValue({ data: {} })
    salesApi.invoice.mockResolvedValue({ data: { refund_payouts: [{ id: 'p1', status: 'pending' }] } })
    const onChanged = vi.fn()
    render(<InvoiceRefundPanel invoice={{ ...baseInvoice, pending_refund_request: { ...pendingReq, kind: 'deposit_refund' } }} canDecide isOwner userId="own-1" canEdit onChanged={onChanged} />)
    fireEvent.click(screen.getByText('Approve'))
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
    expect(toast.success).toHaveBeenCalledWith('Refund recorded, pending at provider')
  })
})


describe('Mark refund done: the approver cannot confirm their own refund', () => {
  it('shows the server message and does not say it worked', async () => {
    const toast = (await import('react-hot-toast')).default as unknown as { success: ReturnType<typeof vi.fn>; error: ReturnType<typeof vi.fn> }
    toast.success.mockClear(); toast.error.mockClear()
    salesApi.markRefundDone.mockRejectedValue({ response: { status: 403, data: { error: 'You approved this refund, so someone else must confirm that it was paid.' } } })
    const payout = { id: 'p1', amount: '500', method: 'card', status: 'pending' as const, status_label: 'Refund pending at provider' }
    render(<InvoiceRefundPanel invoice={{ id: 'inv1', status: 'voided', refund_payouts: [payout] }} canDecide isOwner={false} userId="m" canEdit onChanged={() => {}} />)
    fireEvent.click(screen.getByText('Mark refund done'))
    fireEvent.change(screen.getByLabelText('Provider or bank reference'), { target: { value: 'PSK-9' } })
    fireEvent.click(screen.getByText('Mark done'))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('You approved this refund, so someone else must confirm that it was paid.'))
    expect(toast.success).not.toHaveBeenCalled()
  })
})
