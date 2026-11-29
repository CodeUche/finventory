import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { toKobo, fromKobo, sumAmounts, subtractAmounts } from '@/lib/decimalMoney'
import { glHealthNote } from '@/lib/glHealthMessage'

const mocks = vi.hoisted(() => ({
  whtProposal: vi.fn(),
  rates: vi.fn(),
  undeposited: vi.fn(),
  deposit: vi.fn(),
  unsettled: vi.fn(),
  settle: vi.fn(),
  withholdings: vi.fn(),
}))

vi.mock('@/services/api', () => ({
  cashApi: {
    whtProposal: mocks.whtProposal,
    undepositedCheques: mocks.undeposited,
    depositCheques: mocks.deposit,
    unsettledGateway: mocks.unsettled,
    settleGateway: mocks.settle,
    withholdings: mocks.withholdings,
  },
  whtApi: { rates: mocks.rates },
}))
vi.mock('@/store/authStore', () => ({
  useAuthStore: (sel: (s: unknown) => unknown) => sel({ memberRole: 'owner', user: { is_superuser: false } }),
}))
vi.mock('@/hooks/useDataRefresh', () => ({ useDataRefresh: () => {} }))

import ReceiptWithholdingFields from '@/components/ReceiptWithholdingFields'
import CashHandlingPage from '@/pages/sales/CashHandlingPage'

describe('decimalMoney (exact, no floats)', () => {
  it('adds amounts without drift', () => {
    expect(sumAmounts(['0.1', '0.2', '2,150.0000'])).toBe('2150.30')
    expect(subtractAmounts('4300.00', '4250.00')).toBe('50.00')
    expect(fromKobo(toKobo('1,234.567'))).toBe('1234.57')
    expect(toKobo('abc')).toBe(0n)
    expect(subtractAmounts('10', '12.50')).toBe('-2.50')
  })
})

describe('glHealthNote with the daily checks', () => {
  const ok = { posted: 1, failed: 0, not_configured: 0, pending: 0 }
  it('turns red when a check is off', () => {
    const n = glHealthNote(ok, { is_balanced: true, all_reconciled: true }, { all_ok: false, failing: ['WHT Receivable'] })
    expect(n.tone).toBe('bad')
    expect(n.text).toContain('WHT Receivable')
  })
  it('stays green when all checks pass', () => {
    expect(glHealthNote(ok, null, { all_ok: true, failing: [] }).tone).toBe('good')
  })
})

describe('ReceiptWithholdingFields', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.rates.mockResolvedValue({ data: { results: [{ id: 'r1', transaction_type: 'Supply of goods', company_rate: '2', individual_rate: '2', is_active: true }] } })
    mocks.whtProposal.mockResolvedValue({ data: { base_amount: '2000.00', rate_percent: '10.00', proposed_amount: '200.00', cash_to_receive: '1950.00', warning: '' } })
  })

  it('proposes the tax on the amount before VAT and tells the page what to send', async () => {
    const onChange = vi.fn()
    render(<ReceiptWithholdingFields invoiceId="inv1" amount="2150" onChange={onChange} />)
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.change(await screen.findByLabelText('Tax rate'), { target: { value: '__other__' } })
    fireEvent.change(screen.getByLabelText('Rate in percent'), { target: { value: '10' } })
    await waitFor(
      () => expect(mocks.whtProposal).toHaveBeenCalledWith(expect.objectContaining({ invoice: 'inv1', amount: '2150', rate_percent: '10' })),
      { timeout: 3000 },
    )
    await screen.findByText(/amount before VAT/i)
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ wht_rate_percent: '10', wht_amount: '200.00' })))
  })

  it('shows the server warning when the amount differs', async () => {
    mocks.whtProposal.mockResolvedValue({
      data: { base_amount: '2000.00', rate_percent: '10.00', proposed_amount: '200.00', cash_to_receive: '1950.00', warning: 'Check the figure on the customer credit note.' },
    })
    render(<ReceiptWithholdingFields invoiceId="inv1" amount="2150" onChange={() => {}} />)
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.change(await screen.findByLabelText('Tax rate'), { target: { value: '__other__' } })
    fireEvent.change(screen.getByLabelText('Rate in percent'), { target: { value: '10' } })
    expect(await screen.findByRole('alert', {}, { timeout: 3000 })).toBeTruthy()
  })

  it('says it needs the internet when offline', () => {
    const spy = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    render(<ReceiptWithholdingFields invoiceId="inv1" amount="100" onChange={() => {}} />)
    expect(screen.getByText(/needs an internet connection/i)).toBeTruthy()
    expect(screen.queryByRole('checkbox')).toBeNull()
    spy.mockRestore()
  })
})

describe('CashHandlingPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.undeposited.mockResolvedValue({
      data: {
        results: [
          { id: 'p1', invoice: 'i1', invoice_number: 'INV-1', customer_name: 'Ada', amount: '2150.0000', gross_amount: '2150.0000', wht_amount: '0', cheque_number: '0001', received_at: '2026-11-20T10:00:00Z', cheque_status: 'undeposited' },
          { id: 'p2', invoice: 'i2', invoice_number: 'INV-2', customer_name: 'Bola', amount: '1000.0000', gross_amount: '1000.0000', wht_amount: '0', cheque_number: '0002', received_at: '2026-11-21T10:00:00Z', cheque_status: 'undeposited' },
        ],
      },
    })
    mocks.deposit.mockResolvedValue({ data: {} })
    mocks.unsettled.mockResolvedValue({
      data: { results: [{ id: 'g1', invoice_number: 'INV-3', customer_name: 'Ada', amount: '2150.0000', provider: 'paystack', reference: 'R', received_at: '2026-11-20T10:00:00Z' }] },
    })
    mocks.settle.mockResolvedValue({ data: {} })
    mocks.withholdings.mockResolvedValue({ data: { results: [], outstanding_total: '0', write_off_months: 12 } })
  })

  it('banks the ticked cheques in one deposit and warns when the slip total is different', async () => {
    render(<CashHandlingPage />)
    fireEvent.click(await screen.findByLabelText(/Include cheque 0001/))
    fireEvent.click(screen.getByLabelText(/Include cheque 0002/))
    expect(await screen.findByText(/3,150\.00/)).toBeTruthy()
    fireEvent.change(screen.getByPlaceholderText('0.00'), { target: { value: '3,000' } })
    expect(await screen.findByRole('alert')).toBeTruthy()
    fireEvent.change(screen.getByPlaceholderText('0.00'), { target: { value: '3,150' } })
    fireEvent.click(screen.getByText('Bank these cheques'))
    await waitFor(() => expect(mocks.deposit).toHaveBeenCalledWith(expect.objectContaining({ payment_ids: ['p1', 'p2'], slip_total: '3150' })))
  })

  it('works out the provider fee as the gap and sends the net amount', async () => {
    render(<CashHandlingPage />)
    fireEvent.click(await screen.findByText('Card payments to settle'))
    fireEvent.click(await screen.findByLabelText(/Include payment on INV-3/))
    fireEvent.change(screen.getByPlaceholderText('0.00'), { target: { value: '2,100' } })
    expect(await screen.findByText(/fee is/i)).toBeTruthy()
    fireEvent.click(screen.getByText('Record payout'))
    await waitFor(() => expect(mocks.settle).toHaveBeenCalledWith(expect.objectContaining({ payment_ids: ['g1'], net_amount: '2100' })))
  })

  it('does not call the server for a deposit while offline', async () => {
    render(<CashHandlingPage />)
    fireEvent.click(await screen.findByLabelText(/Include cheque 0001/))
    const spy = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    window.dispatchEvent(new Event('offline'))
    expect(await screen.findByText(/You are offline/)).toBeTruthy()
    expect((screen.getByText('Bank these cheques').closest('button') as HTMLButtonElement).disabled).toBe(true)
    expect(mocks.deposit).not.toHaveBeenCalled()
    spy.mockRestore()
  })
})
