/**
 * Edit Invoice opens showing what the invoice holds: both dates filled in, and the customer
 * suggestion list closed so the first click is not swallowed by its backdrop.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, cleanup, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import EditInvoicePage from '@/pages/sales/EditInvoicePage'
import { useAuthStore } from '@/store/authStore'

const editLines = vi.fn()
const list = vi.fn()

vi.mock('@/services/api', () => ({
  customerApi: {
    list: (...a: unknown[]) => list(...a),
    get: vi.fn(() => Promise.resolve({ data: { id: 'c1', name: 'Ada' } })),
  },
  inventoryApi: {
    sellableProducts: vi.fn(() => Promise.resolve({ data: { results: [] } })),
    warehouses: vi.fn(() => Promise.resolve({ data: { results: [{ id: 'wh1', name: 'Main', is_default: true }] } })),
    product: vi.fn(() => Promise.resolve({ data: { id: 'p1', sku: 'P1', name: 'Goods', selling_price: '100.00', is_taxable: false } })),
  },
  taxApi: { classes: vi.fn(() => Promise.resolve({ data: { results: [] } })) },
  salesApi: {
    invoice: vi.fn(() => Promise.resolve({ data: {
      id: 'i1', invoice_number: 'INV-1', status: 'credit', payment_method: 'credit',
      issue_date: '2026-12-01', due_date: '2026-12-31', customer: 'c1', customer_name: 'Ada',
      warehouse: 'wh1', notes: '', items: [{ product: 'p1', quantity: '1.00', unit_price: '100.0000' }],
    } })),
    editLines: (...a: unknown[]) => editLines(...a),
  },
}))
vi.mock('react-hot-toast', () => ({ default: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))

const afterSearchDelay = () => new Promise((r) => setTimeout(r, 450))

const page = async () => {
  cleanup()
  render(
    <MemoryRouter initialEntries={['/sales/invoices/i1/edit']}>
      <Routes><Route path="/sales/invoices/:id/edit" element={<EditInvoicePage />} /></Routes>
    </MemoryRouter>,
  )
  await waitFor(() => expect(screen.getByText('Goods')).toBeTruthy())
}

describe('Edit Invoice on opening', () => {
  beforeEach(() => {
    editLines.mockReset().mockResolvedValue({ data: {} })
    list.mockReset().mockResolvedValue({ data: { results: [{ id: 'c1', name: 'Ada' }] } })
    useAuthStore.setState({ user: { id: 'u1' }, organisation: { id: 'o1', charges_vat: false } } as never)
  })

  it('shows both dates and saves them back unchanged', async () => {
    await page()
    expect(screen.getByDisplayValue('01/12/2026')).toBeTruthy()
    expect(screen.getByDisplayValue('31/12/2026')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }))
    await waitFor(() => expect(editLines).toHaveBeenCalledTimes(1))
    expect(editLines.mock.calls[0][1]).toMatchObject({ issue_date: '2026-12-01', due_date: '2026-12-31' })
  })

  it('does not open the customer list until the user types, and closes it after a pick', async () => {
    await page()
    await afterSearchDelay()
    expect(list).not.toHaveBeenCalled()
    expect(document.querySelector('.fixed.inset-0')).toBeNull()

    fireEvent.change(screen.getByPlaceholderText(/search customer/i), { target: { value: 'Ad' } })
    await waitFor(() => expect(document.querySelector('.fixed.inset-0')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Ada' }))
    await afterSearchDelay()
    expect(document.querySelector('.fixed.inset-0')).toBeNull()
    expect(list).toHaveBeenCalledTimes(1)
  })
})
