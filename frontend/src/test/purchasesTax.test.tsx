import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const recordInvoice = vi.fn().mockResolvedValue({ data: {} })
const remit = vi.fn().mockResolvedValue({ data: {} })

vi.mock('@/services/api', () => ({
  bypassNextGets: vi.fn(),
  purchaseApi: {
    receivedNotInvoiced: vi.fn().mockResolvedValue({
      data: {
        total_value: '1000.00',
        results: [{ purchase_order_id: 'po1', po_number: 'PO-1', supplier_name: 'Acme', first_received_on: '2026-03-05', days_waiting: 12, value_not_invoiced: '1000.00' }],
      },
    }),
    invoiceProposal: vi.fn().mockResolvedValue({
      data: {
        lines: [{ po_item_id: 'it1', product_name: 'Widget', quantity: '10.00', unit_cost: '100.0000', line_net: '1000.00', vat_amount: '75.00', default_claimable: true, default_reason_text: '' }],
      },
    }),
    recordInvoice: (...a: unknown[]) => recordInvoice(...a),
  },
  whtScheduleApi: {
    list: vi.fn().mockResolvedValue({
      data: {
        note: 'Starting rates.',
        results: [
          { id: 'r1', payment_type: 'goods', label: 'Supply of goods', company_rate: '2.00', individual_rate: '2.00', effective_from: '2025-01-01', is_active: true, notes: '' },
          { id: 'r2', payment_type: 'rent', label: 'Rent, hire and lease', company_rate: '10.00', individual_rate: '10.00', effective_from: '2025-01-01', is_active: true, notes: '' },
        ],
      },
    }),
    settings: vi.fn().mockResolvedValue({ data: { small_vendor_threshold: '2000000.0000', no_tin_multiplier: '2.00', remit_by_day: 21 } }),
    deductions: vi.fn().mockResolvedValue({
      data: {
        results: [{
          id: 'd1', bill_number: 'BILL-1', supplier_name: 'Consult Ltd', supplier_tin: '12345678-0001', payment_type_label: 'Professional',
          rate_percent: '5.00', rate_note: '', base_amount: '3000000.00', wht_amount: '150000.00', net_paid: '3075000.00',
          deduction_date: '2026-03-20', due_date: '2026-04-21', status: 'withheld', overdue: false,
          remittance_reference: '', certificate_number: '', certificate_issued_on: null,
        }],
      },
    }),
    summary: vi.fn().mockResolvedValue({ data: { to_pay_over: '150000.00', count: 1, overdue_amount: '0', overdue_count: 0, next_due_date: '2026-04-21', certificates_outstanding: 1 } }),
    remit: (...a: unknown[]) => remit(...a),
    update: vi.fn(), create: vi.fn(), remove: vi.fn(), updateSettings: vi.fn(), certificate: vi.fn(),
  },
}))

import ReceivedNotInvoicedPanel from '@/components/ReceivedNotInvoicedPanel'
import WhtPurchasesSection from '@/components/WhtPurchasesSection'
import { tinHint, supplierVatWarning } from '@/lib/purchaseTax'

beforeEach(() => { recordInvoice.mockClear(); remit.mockClear() })

describe('supplier TIN and VAT warnings', () => {
  it('checks the TIN shape in plain words', () => {
    expect(tinHint('')).toBe('')
    expect(tinHint('12345678-0001')).toBe('')
    expect(tinHint('12ab')).toMatch(/digits only/)
    expect(tinHint('123')).toMatch(/too short/)
    expect(tinHint('1'.repeat(20))).toMatch(/too long/)
  })
  it('warns when the supplier is not registered or not known', () => {
    expect(supplierVatWarning({ vat_registered: 'no' }, 'X', true)).toMatch(/not VAT registered/)
    expect(supplierVatWarning({ vat_registered: 'unknown', tax_id: '12345678' }, '', true)).toMatch(/invoice number/)
    expect(supplierVatWarning({ vat_registered: 'unknown', tax_id: '12345678' }, 'INV-1', true)).toMatch(/not confirmed/)
    expect(supplierVatWarning({ vat_registered: 'yes' }, '', true)).toBe('')
    expect(supplierVatWarning({ vat_registered: 'no' }, '', false)).toBe('')
  })
})

describe('Goods received, supplier invoice not recorded yet', () => {
  it('lists the order, then records the invoice with the VAT choice', async () => {
    render(<ReceivedNotInvoicedPanel />)
    await waitFor(() => expect(screen.getByText('PO-1')).toBeTruthy())
    expect(screen.getByText(/no VAT is booked until you record their invoice/)).toBeTruthy()
    fireEvent.click(screen.getByText('Record invoice'))
    await waitFor(() => expect(screen.getByText('Widget')).toBeTruthy())
    const line = screen.getByTestId('inv-line-it1')
    const select = line.querySelector('select') as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'no' } })
    fireEvent.click(screen.getAllByText('Record invoice').pop() as HTMLElement)
    await waitFor(() => expect(recordInvoice).toHaveBeenCalled())
    const [id, body] = recordInvoice.mock.calls[0]
    expect(id).toBe('po1')
    expect(body.lines[0]).toMatchObject({ po_item_id: 'it1', vat_claimable: false, vat_reason: 'other', vat_amount: '75.00' })
    expect(body.lines[0].unit_cost).toBeUndefined()   // price unchanged: no price difference sent
  })
})

describe('Withholding tax section', () => {
  it('shows the editable schedule, the tax withheld and pays it over with a reference', async () => {
    render(<WhtPurchasesSection />)
    await waitFor(() => expect(screen.getByText('Supply of goods')).toBeTruthy())
    expect(screen.getByText('Rent, hire and lease')).toBeTruthy()
    expect(screen.getByText(/applied to the payment without VAT/)).toBeTruthy()
    expect(screen.getByText('Consult Ltd')).toBeTruthy()
    // paying over needs a tick and a reference
    fireEvent.click(screen.getByText('Record payment to the tax authority'))
    expect(remit).not.toHaveBeenCalled()
    fireEvent.click(screen.getByLabelText('Pay over BILL-1'))
    const ref = screen.getByLabelText('Payment reference') as HTMLInputElement
    fireEvent.change(ref, { target: { value: 'NRS-77' } })
    fireEvent.click(screen.getByText('Record payment to the tax authority'))
    await waitFor(() => expect(remit).toHaveBeenCalled())
    expect(remit.mock.calls[0][0]).toMatchObject({ deduction_ids: ['d1'], reference: 'NRS-77' })
  })
})

describe('VAT above the standard rate: the reason box', () => {
  const refusal = { response: { status: 400, data: { error: 'The VAT on a line (150.00) is more than the standard rate allows (75.00). Check the figure, or say why it is higher.' } } }

  it('shows no reason box until the server asks, then asks per line and sends the reason', async () => {
    render(<ReceivedNotInvoicedPanel />)
    await waitFor(() => expect(screen.getByText('PO-1')).toBeTruthy())
    fireEvent.click(screen.getByText('Record invoice'))
    await waitFor(() => expect(screen.getByText('Widget')).toBeTruthy())
    expect(screen.queryByTestId('vat-excess-reason')).toBeNull()
    const line = screen.getByTestId('inv-line-it1')
    fireEvent.change(line.querySelectorAll('input[inputmode="decimal"]')[2], { target: { value: '150.00' } })   // VAT cell

    recordInvoice.mockRejectedValueOnce(refusal)
    fireEvent.click(screen.getAllByText('Record invoice').pop() as HTMLElement)
    await waitFor(() => expect(screen.getByTestId('vat-excess-reason')).toBeTruthy())

    // too short: not sent, the person is told
    const box = screen.getByLabelText('Why is the VAT higher than the standard rate?')
    fireEvent.change(box, { target: { value: 'abc' } })
    expect(screen.getByText(/at least 5 characters/)).toBeTruthy()
    recordInvoice.mockClear()
    fireEvent.click(screen.getAllByText('Record invoice').pop() as HTMLElement)
    expect(recordInvoice).not.toHaveBeenCalled()

    fireEvent.change(box, { target: { value: 'Extra import levy' } })
    recordInvoice.mockResolvedValueOnce({ data: {} })
    fireEvent.click(screen.getAllByText('Record invoice').pop() as HTMLElement)
    await waitFor(() => expect(recordInvoice).toHaveBeenCalled())
    expect(recordInvoice.mock.calls[0][1].lines[0]).toMatchObject({ vat_amount: '150.00', vat_excess_reason: 'Extra import levy' })
  })
})

describe('No-TIN multiplier is limited to 1 to 3', () => {
  it('the rule', async () => {
    const { noTinMultiplierError } = await import('@/components/WhtPurchasesSection')
    expect(noTinMultiplierError('1')).toBeNull()
    expect(noTinMultiplierError('2.5')).toBeNull()
    expect(noTinMultiplierError('3')).toBeNull()
    expect(noTinMultiplierError('0.5')).toMatch(/1 to 3/)
    expect(noTinMultiplierError('4')).toMatch(/1 to 3/)
    expect(noTinMultiplierError('10')).toMatch(/1 to 3/)
    expect(noTinMultiplierError('')).toMatch(/number/)
  })

  it('the screen blocks Save for a value out of range and allows it again in range', async () => {
    render(<WhtPurchasesSection />)
    const box = await screen.findByLabelText('No-TIN rate multiplier')
    const save = () => (box.parentElement as HTMLElement).querySelector('button') as HTMLButtonElement
    fireEvent.change(box, { target: { value: '5' } })
    expect(save().disabled).toBe(true)
    expect(screen.getByRole('alert').textContent).toMatch(/1 to 3/)
    fireEvent.change(box, { target: { value: '3' } })
    expect(save().disabled).toBe(false)
  })
})
