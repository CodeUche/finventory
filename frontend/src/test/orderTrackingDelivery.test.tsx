/** Public order tracking shows the delivery charge and the VAT on it, so the rows add up to the total. */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, cleanup } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import OrderTrackingPage from '@/pages/shop/OrderTrackingPage'

const order = vi.hoisted(() => ({ current: {} as Record<string, unknown> }))
vi.mock('@/services/shopApi', () => ({
  shopApi: {
    info: () => Promise.resolve({ data: { slug: 'kates', name: "Kate's Stores", logo: '', currency: 'NGN', accent_colour: '#12694A', whatsapp: '' } }),
    order: () => Promise.resolve({ data: order.current }),
  },
}))

const base = {
  reference: 'ABC12345', status: 'placed', status_label: 'Placed', fulfilment: 'delivery', customer_name: 'Ada',
  delivery_address: '12 Allen Ave', note: '', subtotal: '1075.00', created_at: '2026-12-01',
  items: [{ product_name: 'Taxed goods', quantity: '1', unit_price: '1075.00', line_total: '1075.00' }],
}
const show = async () => {
  render(
    <MemoryRouter initialEntries={['/s/kates/order/ABC12345']}>
      <Routes><Route path="/s/:slug/order/:reference" element={<OrderTrackingPage />} /></Routes>
    </MemoryRouter>,
  )
  await screen.findByText('Total', {}, { timeout: 10000 })
}
afterEach(() => cleanup())

describe('OrderTrackingPage money rows', () => {
  it('shows Delivery and VAT on delivery between the goods and the total', async () => {
    order.current = { ...base, delivery_fee: '500.00', delivery_vat: '37.50', total: '1612.50' }
    await show()
    expect(screen.getByTestId('tracking-delivery').textContent).toContain('500.00')
    expect(screen.getByTestId('tracking-delivery-vat').textContent).toContain('37.50')
    expect(screen.getByText(/1,612\.50/)).toBeTruthy()
  })
  it('shows no delivery rows for a pickup order', async () => {
    order.current = { ...base, fulfilment: 'pickup', delivery_fee: '0.00', delivery_vat: '0.00', total: '1075.00' }
    await show()
    expect(screen.queryByTestId('tracking-delivery')).toBeNull()
    expect(screen.queryByTestId('tracking-delivery-vat')).toBeNull()
  })
  it('shows a free delivery with VAT-free total without a zero VAT row', async () => {
    order.current = { ...base, delivery_fee: '0.00', delivery_vat: '0.00', total: '1075.00' }
    await show()
    expect(screen.queryByTestId('tracking-delivery-vat')).toBeNull()
  })
  it('shows a VAT-inclusive delivery fee as the customer pays it, with no VAT row on top', async () => {
    order.current = { ...base, delivery_fee: '1395.35', delivery_vat: '104.65', delivery_vat_included: '104.65', total: '2575.00' }
    await show()
    expect(screen.getByTestId('tracking-delivery').textContent).toContain('1,500.00')
    expect(screen.queryByTestId('tracking-delivery-vat')).toBeNull()
  })
})
