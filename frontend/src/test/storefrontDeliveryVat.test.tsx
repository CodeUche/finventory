/**
 * Storefront checkout: the delivery fee and the VAT on it come from the server's quote (the same code that prices
 * the order and the invoice), never from sums done on the page, and the placed order shows the same figures.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, cleanup, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import StorefrontPage from '@/pages/shop/StorefrontPage'

const quote = vi.fn()
const placeOrder = vi.fn()

vi.mock('@/services/shopApi', () => ({
  shopApi: {
    info: () => Promise.resolve({ data: {
      slug: 'kates', name: "Kate's Stores", logo: '', currency: 'NGN', headline: '', about: '', whatsapp: '',
      delivery_note: '', accent_colour: '#12694A', accepts_orders: true, minimum_order: '0',
      free_delivery_threshold: null, fixed_delivery_charge: '500',
      payment: { card: false, virtual_account: false, bank_transfer: false, bank_accounts: [] },
    } }),
    products: () => Promise.resolve({ data: { results: [{
      id: 'p1', name: 'Taxed goods', description: '', category_name: '', unit_of_measure: 'pcs',
      selling_price: '1075.00', vat_included: '75.00', image: '', in_stock: true }] } }),
    quote: (...a: unknown[]) => quote(...a),
    placeOrder: (...a: unknown[]) => placeOrder(...a),
  },
  shopError: (_e: unknown, fallback: string) => fallback,
}))

const SLOW = { timeout: 15000 }

const renderShop = async () => {
  cleanup()
  render(
    <MemoryRouter initialEntries={['/s/kates']}>
      <Routes><Route path="/s/:slug" element={<StorefrontPage />} /></Routes>
    </MemoryRouter>,
  )
  // Every step waits for the thing it needs, with a generous limit, so a slow machine only makes it slower.
  fireEvent.click(await screen.findByRole('button', { name: 'Add to basket' }, SLOW))
  fireEvent.click(await screen.findByRole('button', { name: /^1$/ }, SLOW))      // open the basket (shows the count)
  fireEvent.click(await screen.findByRole('button', { name: 'delivery' }, SLOW))
}

describe('Storefront checkout uses the server quote', () => {
  beforeEach(() => {
    quote.mockReset()
    placeOrder.mockReset()
    quote.mockResolvedValue({ data: {
      subtotal: '1075.00', delivery_fee: '500.00', delivery_vat: '37.50', total: '1612.50', vat_included: '75.00' } })
  })

  it('shows the delivery, the VAT on the delivery and the quoted total, all from the server', async () => {
    await renderShop()
    await waitFor(() => expect(screen.getByTestId('quote-delivery-vat').textContent).toContain('37.50'), SLOW)
    expect(await screen.findByText('₦1,612.50', {}, SLOW)).toBeTruthy()
    // the request carries the cart and how it will be fulfilled, nothing priced by the page
    // wait for the quote that was asked for delivery (an earlier quote may still be settling on a slow machine)
    await waitFor(() => {
      const last = quote.mock.calls[quote.mock.calls.length - 1]?.[1]
      expect(last?.fulfilment).toBe('delivery')
    }, SLOW)
    const body = quote.mock.calls[quote.mock.calls.length - 1]?.[1]
    expect(body.items).toEqual([{ product: 'p1', quantity: '1' }])
  }, 30000)

  it('the basket and the placed order show the same VAT number', async () => {
    await renderShop()
    await waitFor(() => expect(screen.getByTestId('quote-delivery-vat')).toBeTruthy(), SLOW)
    // 75 on the goods + 37.50 on the delivery, and the total is not changed
    expect((await screen.findByText(/Includes VAT of/, {}, SLOW)).textContent).toContain('112.50')
    expect(await screen.findByText('₦1,612.50', {}, SLOW)).toBeTruthy()
  }, 30000)

  it('the placed order shows the delivery, the VAT on it and the total the server saved', async () => {
    placeOrder.mockResolvedValue({ data: {
      reference: 'ABC12345', status: 'placed', status_label: 'Placed', fulfilment: 'delivery', customer_name: 'Ada',
      delivery_address: '12 Allen Ave', note: '', subtotal: '1075.00', delivery_fee: '500.00', delivery_vat: '37.50',
      total: '1612.50', created_at: '2026-12-01',
      items: [{ product_name: 'Taxed goods', quantity: '1', unit_price: '1075.00', line_total: '1075.00', vat_amount: '75.00' }] } })
    await renderShop()
    await waitFor(() => expect(screen.getByTestId('quote-delivery-vat')).toBeTruthy(), SLOW)
    fireEvent.change(await screen.findByPlaceholderText('Your name', {}, SLOW), { target: { value: 'Ada' } })
    fireEvent.change(screen.getByPlaceholderText('Phone number'), { target: { value: '08030000000' } })
    fireEvent.change(screen.getByPlaceholderText('Where should we deliver?'), { target: { value: '12 Allen Ave' } })
    fireEvent.click(await screen.findByRole('button', { name: /place order/i }, SLOW))
    await waitFor(() => expect(screen.getByTestId('placed-delivery-vat').textContent).toContain('37.50'), SLOW)
    expect(await screen.findByText('₦1,612.50', {}, SLOW)).toBeTruthy()
    expect((await screen.findByText(/Includes VAT of/, {}, SLOW)).textContent).toContain('112.50')    // 75 on the goods + 37.50 on the delivery
  }, 30000)
})
