import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const mocks = vi.hoisted(() => ({ whtProposal: vi.fn(), whtPaymentTypes: vi.fn(), rates: vi.fn() }))

vi.mock('@/services/api', () => ({
  cashApi: { whtProposal: mocks.whtProposal, whtPaymentTypes: mocks.whtPaymentTypes },
  whtApi: { rates: mocks.rates },
}))

import ReceiptWithholdingFields from '@/components/ReceiptWithholdingFields'

const TYPES = [
  { code: 'goods', label: 'Supply of goods', company_rate: '2.00', individual_rate: '2.00' },
  { code: 'royalty', label: 'Royalty', company_rate: '10.00', individual_rate: '5.00' },
]
const PROPOSAL = { base_amount: '2000.00', rate_percent: '2.00', proposed_amount: '40.00', cash_to_receive: '2110.00', warning: '' }

async function openPanel(onChange = vi.fn()) {
  render(<ReceiptWithholdingFields invoiceId="inv1" amount="2150" onChange={onChange} />)
  fireEvent.click(screen.getByRole('checkbox'))
  await screen.findByRole('option', { name: /Supply of goods/ })
  return onChange
}

describe('Receipt withholding: payment type from the rate schedule', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.rates.mockResolvedValue({ data: { results: [{ id: 'r1', transaction_type: 'Old list row', company_rate: '7', individual_rate: '7', is_active: true }] } })
    mocks.whtPaymentTypes.mockResolvedValue({ data: { results: TYPES } })
    mocks.whtProposal.mockResolvedValue({ data: PROPOSAL })
  })

  it('proposes at the schedule rate, stays editable and sends the payment type', async () => {
    const onChange = await openPanel()
    fireEvent.change(screen.getByLabelText('Tax rate'), { target: { value: 'type:goods' } })
    await waitFor(
      () => expect(mocks.whtProposal).toHaveBeenCalledWith(expect.objectContaining({ invoice: 'inv1', amount: '2150', payment_type: 'goods', payee_type: 'company' })),
      { timeout: 3000 },
    )
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ wht_payment_type: 'goods', wht_payee_type: 'company', wht_amount: '40.00' })))
    // the amount is still the person's to change
    const box = screen.getByPlaceholderText('0.00') as HTMLInputElement
    fireEvent.change(box, { target: { value: '43' } })
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ wht_amount: '43' })))
    await waitFor(
      () => expect(mocks.whtProposal).toHaveBeenLastCalledWith(expect.objectContaining({ entered_amount: '43' })),
      { timeout: 3000 },
    )
  })

  it('shows the server warning when the entered amount differs', async () => {
    mocks.whtProposal.mockResolvedValue({ data: { ...PROPOSAL, warning: '2% of the amount before VAT is 40.00, not 43.00.' } })
    await openPanel()
    fireEvent.change(screen.getByLabelText('Tax rate'), { target: { value: 'type:goods' } })
    expect(await screen.findByRole('alert', {}, { timeout: 3000 })).toBeTruthy()
  })

  it('asks company or individual only when the two rates differ', async () => {
    const onChange = await openPanel()
    fireEvent.change(screen.getByLabelText('Tax rate'), { target: { value: 'type:goods' } })
    expect(screen.queryByLabelText('Paid to us as')).toBeNull()
    fireEvent.change(screen.getByLabelText('Tax rate'), { target: { value: 'type:royalty' } })
    fireEvent.change(screen.getByLabelText('Paid to us as'), { target: { value: 'individual' } })
    await waitFor(
      () => expect(mocks.whtProposal).toHaveBeenLastCalledWith(expect.objectContaining({ payment_type: 'royalty', payee_type: 'individual' })),
      { timeout: 3000 },
    )
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ wht_payee_type: 'individual' })))
  })

  it('falls back to the older rate list and a typed rate when the schedule is empty', async () => {
    mocks.whtPaymentTypes.mockResolvedValue({ data: { results: [] } })
    const onChange = vi.fn()
    render(<ReceiptWithholdingFields invoiceId="inv1" amount="2150" onChange={onChange} />)
    fireEvent.click(screen.getByRole('checkbox'))
    await screen.findByRole('option', { name: /Old list row/ })
    expect(screen.getByRole('option', { name: /Another rate/ })).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Tax rate'), { target: { value: 'r1' } })
    await waitFor(
      () => expect(mocks.whtProposal).toHaveBeenCalledWith(expect.objectContaining({ wht_rate_id: 'r1' })),
      { timeout: 3000 },
    )
  })

  it('still works when the payment types cannot be loaded', async () => {
    mocks.whtPaymentTypes.mockRejectedValue(new Error('offline'))
    render(<ReceiptWithholdingFields invoiceId="inv1" amount="2150" onChange={() => {}} />)
    fireEvent.click(screen.getByRole('checkbox'))
    expect(await screen.findByRole('option', { name: /Old list row/ })).toBeTruthy()
  })
})

describe('Receipt withholding: when the server refuses the amount', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.rates.mockResolvedValue({ data: { results: [] } })
    mocks.whtPaymentTypes.mockResolvedValue({ data: { results: TYPES } })
    mocks.whtProposal.mockResolvedValue({ data: PROPOSAL })
  })

  it('always sends the payment type or the rate together with the amount', async () => {
    const onChange = await openPanel()
    // an amount with no rate chosen is never sent on its own
    fireEvent.change(screen.getByPlaceholderText('0.00'), { target: { value: '50' } })
    expect(screen.getByTestId('wht-needs-rate')).toBeTruthy()
    expect(onChange).not.toHaveBeenCalledWith(expect.objectContaining({ wht_amount: '50' }))
    fireEvent.change(screen.getByLabelText('Tax rate'), { target: { value: 'type:goods' } })
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ wht_payment_type: 'goods', wht_amount: expect.any(String) })), { timeout: 3000 })
  })

  it('shows the server message and takes the person to the credit note box', async () => {
    const msg = "The tax withheld (900.00) is more than the expected 40.00 (2% of 2,000.00 before VAT). Enter the reference on the customer's credit note to record it."
    render(<ReceiptWithholdingFields invoiceId="inv1" amount="2150" onChange={vi.fn()} refusal={msg} />)
    fireEvent.click(screen.getByRole('checkbox'))
    expect((await screen.findByTestId('wht-refusal')).textContent).toBe(msg)
    await waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText('Credit note number')))
    expect((screen.getByLabelText('Credit note number') as HTMLInputElement).placeholder).toMatch(/needed/)
  })

  it('a manager-only refusal shows the message without pushing the credit note box', async () => {
    render(<ReceiptWithholdingFields invoiceId="inv1" amount="2150" onChange={vi.fn()}
      refusal="Only a manager can record a higher figure." />)
    fireEvent.click(screen.getByRole('checkbox'))
    expect((await screen.findByTestId('wht-refusal')).textContent).toMatch(/Only a manager/)
    expect((screen.getByLabelText('Credit note number') as HTMLInputElement).placeholder).not.toMatch(/needed/)
  })
})
