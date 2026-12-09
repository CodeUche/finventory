import { describe, it, expect } from 'vitest'
import { invoiceVatSplit } from '@/lib/invoicePdf'

// Mixed invoice: one VAT-inclusive line (VAT 75.00 inside 1,075.00), one VAT-added line (100.00 + 7.50 on top).
const items = [
  { product_name: 'Inclusive', quantity: '1', unit_price: '1075.00', line_total: '1075.00', tax_amount: '75.00' },
  { product_name: 'Exclusive', quantity: '1', unit_price: '100.00', line_total: '107.50', tax_amount: '7.50' },
] as any

describe('invoice PDF VAT split', () => {
  it('shows only the VAT added on top, and the included VAT as a note', () => {
    const inv = { items, tax_amount: '82.50', shipping_tax_amount: '0' } as any
    const s = invoiceVatSplit(inv)
    expect(s.added).toBe(7.5)
    expect(s.includedInItems).toBe(75)
    // rows add up: subtotal (1175.00) + added VAT = total (1182.50)
    expect(1175 + s.added).toBe(1182.5)
  })

  it('keeps delivery VAT out of the goods VAT', () => {
    const inv = { items, tax_amount: '90.00', shipping_tax_amount: '7.50' } as any
    const s = invoiceVatSplit(inv)
    expect(s.added).toBe(7.5)
    expect(s.includedInItems).toBe(75)
  })

  it('all VAT added on top when nothing is inclusive', () => {
    const s = invoiceVatSplit({ items: [items[1]], tax_amount: '7.50', shipping_tax_amount: '0' } as any)
    expect(s.added).toBe(7.5)
    expect(s.includedInItems).toBe(0)
  })
})
