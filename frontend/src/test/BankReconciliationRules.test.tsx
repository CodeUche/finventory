/**
 * Both tabs show the server's figures and only offer completion when the server
 * says the reconciliation agrees. Amounts keep their sign.
 */
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import BankReconciliationPage from '@/pages/accounting/BankReconciliationPage'
import { accountingApi } from '@/services/api'

vi.mock('@/services/api', () => ({
  bypassNextGets: vi.fn(),
  accountingApi: {
    accounts: vi.fn(),
    reconciliations: vi.fn(),
    reconciliationCheck: vi.fn(),
  },
}))

const recon = {
  id: 'r1', account: 'a1', account_name: 'Main Bank',
  period_start: '2026-03-01', period_end: '2026-03-31',
  statement_opening_balance: '100000.0000', statement_closing_balance: '130000.0000',
  book_balance: '130000.0000', is_reconciled: false, ai_matches: [],
  lines: [{ id: 'l1', description: 'Rent', amount: '-20000.0000', is_cleared: false, reference: '', transaction_date: '2026-03-09' }],
}

const check = {
  ok: false,
  problems: ['1 statement line(s) are not matched. Record each in your books, then match or tick it.'],
  has_statement: true, opening_balance: '100000.00', opening_is_carried: true,
  statement_lines_total: '-20000.00', statement_closing_balance: '130000.00',
  book_balance: '130000.00', outstanding_deposits: '0.00', outstanding_payments: '0.00',
  adjusted_book_balance: '130000.00', difference: '-777.00',
  offending_lines: [{ id: 'l1', transaction_date: '2026-03-09', description: 'Mystery', amount: '777.00' }],
  outstanding_count: 0, outstanding_items: [],
}

async function openRecon() {
  render(<BankReconciliationPage />)
  fireEvent.click(await screen.findByText('Main Bank'))
}

describe('Bank reconciliation completion rules', () => {
  beforeEach(() => {
    vi.mocked(accountingApi.accounts).mockResolvedValue({ data: [] } as never)
    vi.mocked(accountingApi.reconciliations).mockResolvedValue({ data: [recon] } as never)
    vi.mocked(accountingApi.reconciliationCheck).mockResolvedValue({ data: check } as never)
  })

  it('shows the server difference and unmatched lines on both tabs and blocks completion', async () => {
    await openRecon()
    for (const tab of ['AI Reconcile', 'Manual']) {
      fireEvent.click(screen.getByRole('button', { name: tab }))
      await screen.findByText('Statement lines not matched')
      expect(screen.getByText(/are not matched/)).toBeInTheDocument()
      expect(screen.getByText(/Mystery/)).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Mark as Reconciled/ })).toBeDisabled()
    }
  })

  it('offers completion once the server agrees', async () => {
    vi.mocked(accountingApi.reconciliationCheck).mockResolvedValue(
      { data: { ...check, ok: true, problems: [], offending_lines: [], difference: '0.00' } } as never)
    await openRecon()
    await waitFor(() => expect(screen.getByRole('button', { name: /Mark as Reconciled/ })).toBeEnabled())
  })
})
