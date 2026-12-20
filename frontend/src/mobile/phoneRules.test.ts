import { describe, expect, it } from 'vitest'
import { bumpQuantity, koboText, netKobo, quantityProblem, totalRangeKobo } from './saleTotal'
import { paymentProblem } from './screens/RecordPayment'
import { receiptText, shareReceipt, type Sharer } from './receipt'
import type { PhoneInvoice } from '@/types/phone'

describe('quantity rules', () => {
  it('accepts up to 2 decimals and refuses 3 with a clear message', () => {
    expect(quantityProblem('2')).toBeNull()
    expect(quantityProblem('1.25')).toBeNull()
    expect(quantityProblem('1.255')).toMatch(/at most 2 decimal places/)
    expect(quantityProblem('0')).toMatch(/more than zero/)
    expect(quantityProblem('')).toMatch(/number/)
    expect(quantityProblem('10001')).toMatch(/10,000/)
  })
  it('adds one without floating point mistakes', () => {
    expect(bumpQuantity('0.57', 1)).toBe('1.57')
    expect(bumpQuantity('1', 1)).toBe('2')
    expect(bumpQuantity('2.5', -1)).toBe('1.5')
    expect(bumpQuantity('8.2', 1)).toBe('9.2')
  })
})

describe('payment rules', () => {
  it('accepts exactly the balance and refuses one kobo more', () => {
    expect(paymentProblem('2225.00', '2225.00')).toBeNull()
    expect(paymentProblem('2225.01', '2225.00')).toMatch(/more than what is still owed/)
    expect(paymentProblem('0', '10')).toMatch(/more than zero/)
    expect(paymentProblem('10.123', '100')).toMatch(/2500/)
    expect(paymentProblem('-5', '100')).toMatch(/naira/)
  })
})

const INV = {
  id: 'i1', invoice_number: 'INV-1', issue_date: '2026-12-01', customer_name: 'Ada',
  items: [{ id: 'l1', product_name: 'Rice', quantity: '2.0000', unit_price: '1000.0000', line_total: '2150.00' }],
  subtotal: '2000.00', tax_amount: '150.00', total_amount: '2150.00', amount_paid: '2150.00', amount_due: '0.00',
  firs_status: 'submitted',
} as unknown as PhoneInvoice

describe('receipt', () => {
  it('shows server figures with separators, VAT only when charged, and no VAT-invoice claim', () => {
    const t = receiptText({ ...INV, tax_amount: '0.00' } as PhoneInvoice, 'Ada Fabrics')
    expect(t).toContain('Total: ₦2,150.00')
    expect(t).not.toMatch(/VAT/)
    expect(receiptText(INV, 'Ada Fabrics')).toContain('VAT: ₦150.00')
    expect(receiptText(INV, 'Ada Fabrics')).toContain('waiting for approval')
    expect(t).not.toMatch(/—|web|browser/i)
  })
  it('falls through the sharing ways in order', async () => {
    const make = (name: string, ok: boolean, result: 'shared' | 'show'): Sharer => ({ name, available: () => ok, share: async () => result })
    expect(await shareReceipt('t', 'x', [make('a', false, 'shared'), make('b', true, 'shared')])).toBe('shared')
    expect(await shareReceipt('t', 'x', [make('a', true, 'show'), make('b', true, 'shared')])).toBe('shared')
    expect(await shareReceipt('t', 'x', [make('a', false, 'shared')])).toBe('show')
  })
})

describe('total before saving when the tax type is unknown', () => {
  const line = { quantity: '2', unitPrice: '1000', vatRate: '7.5', inclusive: false }
  it('shows both ends: price already holds VAT, or VAT on top', () => {
    const r = totalRangeKobo([{ ...line, unitPrice: '1075', taxUnknown: true }])
    expect(koboText(r.low)).toBe('2150.00')
    expect(koboText(r.high)).toBe('2311.25')
  })
  it('is one exact figure when the tax type is known or there is no VAT', () => {
    const known = totalRangeKobo([{ ...line, inclusive: true, unitPrice: '1075', taxUnknown: false }])
    expect(known.low).toBe(known.high)
    const none = totalRangeKobo([{ ...line, vatRate: '0', taxUnknown: false }])
    expect(koboText(none.low)).toBe('2000.00')
  })
  it('works out "before tax" as total less VAT', () => {
    expect(koboText(netKobo('2150.00', '150.00'))).toBe('2000.00')
    expect(koboText(netKobo('3225.00', '225.00'))).toBe('3000.00')
  })
})
