/**
 * Edit Invoice: the total on the page is the total the server saves, delivery VAT included.
 *
 * Rules the page must follow (and the server enforces, see backend test_delivery_vat_parity.py):
 *  - an invoice raised under the delivery-VAT rule keeps it: the page shows "VAT on delivery" and the total with it;
 *  - an invoice raised before the rule does not get it from an edit: no VAT row, and a plain note says so;
 *  - the old whole-invoice adjustment is carried forward, as the server does.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, cleanup, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import EditInvoicePage from '@/pages/sales/EditInvoicePage'
import { useAuthStore } from '@/store/authStore'

const editLines = vi.fn()
let invoice: Record<string, unknown> = {}

const taxedProduct = {
  id: 'p1', sku: 'P1', name: 'Taxed goods', selling_price: '1000.00', is_taxable: true, tax_class: 'vat',
  tax_type: 'exclusive', unit_of_measure: 'pcs', total_stock: 10,
}

vi.mock('@/services/api', () => ({
  customerApi: {
    list: vi.fn(() => Promise.resolve({ data: { results: [] } })),
    get: vi.fn(() => Promise.resolve({ data: { id: 'c1', name: 'Ada' } })),
  },
  inventoryApi: {
    sellableProducts: vi.fn(() => Promise.resolve({ data: { results: [] } })),
    warehouses: vi.fn(() => Promise.resolve({ data: { results: [{ id: 'wh1', name: 'Main', is_default: true }] } })),
    product: vi.fn(() => Promise.resolve({ data: taxedProduct })),
  },
  taxApi: { classes: vi.fn(() => Promise.resolve({ data: { results: [{ id: 'vat', name: 'VAT', rate: '7.5' }] } })) },
  salesApi: {
    invoice: vi.fn(() => Promise.resolve({ data: invoice })),
    editLines: (...a: unknown[]) => editLines(...a),
  },
}))
vi.mock('react-hot-toast', () => ({ default: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))

const baseInvoice = {
  id: 'i1', invoice_number: 'INV-1', status: 'credit', payment_method: 'credit', issue_date: '2026-12-01',
  customer: 'c1', customer_name: 'Ada', warehouse: 'wh1', notes: '', shipping_amount: '500.0000',
  items: [{ product: 'p1', quantity: '2.00', unit_price: '1000.0000', discount_percent: '0.00' }],
}

const page = async () => {
  cleanup()
  render(
    <MemoryRouter initialEntries={['/sales/invoices/i1/edit']}>
      <Routes><Route path="/sales/invoices/:id/edit" element={<EditInvoicePage />} /></Routes>
    </MemoryRouter>,
  )
  await waitFor(() => expect(screen.getByText(/Edit Invoice INV-1/)).toBeTruthy())
  await waitFor(() => expect(screen.getByText('Taxed goods')).toBeTruthy())
}

describe('Edit Invoice totals', () => {
  beforeEach(() => {
    editLines.mockReset()
    useAuthStore.setState({ user: { id: 'u1' }, organisation: { id: 'o1', charges_vat: true } } as never)
  })

  it('an invoice raised under the delivery-VAT rule shows VAT on delivery and totals to the saved figure', async () => {
    invoice = { ...baseInvoice, delivery_vat_applied: true, adjustment_amount: '0.0000' }
    await page()
    // 2 x 1,000 + 150 VAT + delivery 500 + 37.50 VAT on the delivery = 2,687.50 (the server's own figure)
    await waitFor(() => expect(screen.getByTestId('edit-delivery-vat').textContent).toBe('+ ₦37.50'))
    expect(screen.getByText('₦2,687.50')).toBeTruthy()
    expect(screen.queryByTestId('edit-delivery-vat-note')).toBeNull()
  })

  it('an invoice raised before the rule keeps its delivery without VAT and says so', async () => {
    invoice = { ...baseInvoice, delivery_vat_applied: false, adjustment_amount: '0.0000' }
    await page()
    await waitFor(() => expect(screen.getByTestId('edit-delivery-vat-note')).toBeTruthy())
    expect(screen.queryByTestId('edit-delivery-vat')).toBeNull()
    expect(screen.getByText('₦2,650.00')).toBeTruthy()      // 2,000 + 150 + 500, no delivery VAT
  })

  it('the old whole-invoice adjustment is carried into the total like the server does', async () => {
    invoice = { ...baseInvoice, delivery_vat_applied: true, adjustment_amount: '-100.0000' }
    await page()
    // goods 1,900 + 142.50 VAT, delivery 500 + 37.50 VAT = 2,580
    await waitFor(() => expect(screen.getByText('₦2,580.00')).toBeTruthy())
  })

  it('saving sends the delivery charge only (the server adds its VAT by the invoice own rule)', async () => {
    invoice = { ...baseInvoice, delivery_vat_applied: true, adjustment_amount: '0.0000' }
    editLines.mockResolvedValue({ data: {} })
    await page()
    fireEvent.click(screen.getByRole('button', { name: /save|update/i }))
    await waitFor(() => expect(editLines).toHaveBeenCalledTimes(1))
    const body = editLines.mock.calls[0][1]
    expect(body.shipping_amount).toBe('500.0000')
    expect(body.shipping_tax_amount).toBeUndefined()
  })
})
