/**
 * Frontend vs backend parity for the delivery-charge VAT: lib/saleMath.ts must give, to the kobo, the figures the
 * server saved for the same basket.
 *
 * The vectors are real invoices created by the backend (backend/apps/sales/test_delivery_vat_parity.py writes them
 * to backend/apps/sales/fixtures/delivery_vat_vectors.json and fails if the file goes stale), so the two
 * implementations cannot drift: change one and one of the two test files goes red.
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { saleBreakdown, splitDelivery, type SaleLineInput } from '../lib/saleMath'

interface Vector {
  name: string
  deliveryVat: boolean
  followsPrices: boolean
  shipping: string
  adjustment: string
  lines: { unitPrice: string; quantity: string; discountPercent: string; taxRate: string; inclusive: boolean }[]
  expected: {
    subtotal: string; discount: string; tax: string; deliveryTax: string; total: string
    lines: { tax: string; lineTotal: string; deliveryShare: string; deliveryTax: string }[]
  }
}

// vitest runs from frontend/: the fixture sits in the backend app that writes it
const file = resolve(process.cwd(), '../backend/apps/sales/fixtures/delivery_vat_vectors.json')
const vectors: Vector[] = JSON.parse(readFileSync(file, 'utf-8')).vectors

const f2 = (n: number) => n.toFixed(2)
const toInput = (l: Vector['lines'][number]): SaleLineInput => ({
  unitPrice: Number(l.unitPrice), quantity: Number(l.quantity), discountPercent: Number(l.discountPercent),
  taxRate: Number(l.taxRate), inclusive: l.inclusive,
})

describe('saleMath equals the server for every committed vector', () => {
  it('has a real set of vectors, on and off, with and without delivery VAT', () => {
    expect(vectors.length).toBeGreaterThanOrEqual(60)
    expect(vectors.some((v) => v.deliveryVat && Number(v.expected.deliveryTax) > 0)).toBe(true)
    expect(vectors.some((v) => !v.deliveryVat && Number(v.shipping) > 0)).toBe(true)
    expect(vectors.some((v) => v.lines.length > 1 && new Set(v.lines.map((l) => l.taxRate)).size > 1)).toBe(true)
    expect(vectors.some((v) => v.lines.some((l) => l.inclusive))).toBe(true)
    expect(vectors.some((v) => Number(v.adjustment) !== 0)).toBe(true)
    expect(vectors.some((v) => v.followsPrices && v.lines.every((l) => l.inclusive) && Number(v.shipping) > 0)).toBe(true)
  })

  for (const v of vectors) {
    it(v.name, () => {
      const b = saleBreakdown(v.lines.map(toInput), Number(v.shipping), Number(v.adjustment), v.deliveryVat, v.followsPrices)
      expect(b.adjustmentError).toBeNull()
      expect(f2(b.subtotal)).toBe(v.expected.subtotal)
      expect(f2(b.discount)).toBe(v.expected.discount)
      expect(f2(b.tax)).toBe(v.expected.tax)
      expect(f2(b.deliveryTax)).toBe(v.expected.deliveryTax)
      expect(f2(b.total)).toBe(v.expected.total)
      // every line (the server's saved rows have no order of their own: compare sorted)
      const lines = b.lines.map((l, i) => ({
        tax: f2(l.tax), lineTotal: f2(l.lineTotal),
        deliveryShare: f2(b.delivery.shares[i]), deliveryTax: f2(b.delivery.vats[i]),
      })).sort((a, c) => (a.tax + a.lineTotal + a.deliveryShare + a.deliveryTax)
        .localeCompare(c.tax + c.lineTotal + c.deliveryShare + c.deliveryTax, 'en', { numeric: true }))
      const want = [...v.expected.lines].sort((a, c) => (a.tax + a.lineTotal + a.deliveryShare + a.deliveryTax)
        .localeCompare(c.tax + c.lineTotal + c.deliveryShare + c.deliveryTax, 'en', { numeric: true }))
      expect(lines).toEqual(want)
    })
  }
})

describe('splitDelivery, the accountant and tax examples', () => {
  it('goods 1,000 + delivery 100 at 7.5%: delivery VAT 7.50 and a total of 1,182.50', () => {
    const b = saleBreakdown([{ unitPrice: 1000, quantity: 1, taxRate: 7.5 }], 100, 0, true)
    expect(b.tax).toBe(75)
    expect(b.deliveryTax).toBe(7.5)
    expect(b.total).toBe(1182.5)
  })
  it('a mixed basket splits the delivery by line value, each share at its own rate', () => {
    // 1,000 taxed + 1,000 untaxed, delivery 400: half is taxable, 400 x 50% x 7.5% = 15
    const s = splitDelivery(400, [{ value: 1000, rate: 7.5 }, { value: 1000, rate: 0 }])
    expect(s.shares).toEqual([200, 200])
    expect(s.vats).toEqual([15, 0])
    expect(s.vat).toBe(15)
  })
  it('the last line takes the rounding remainder so the shares add up to the charge exactly', () => {
    const s = splitDelivery(100.01, [{ value: 333.33, rate: 7.5 }, { value: 333.33, rate: 7.5 }, { value: 333.34, rate: 7.5 }])
    expect(s.shares.reduce((a, x) => a + Math.round(x * 100), 0)).toBe(10001)
    expect(s.shares[2]).toBe(Number(((10001 - Math.round(s.shares[0] * 100) - Math.round(s.shares[1] * 100)) / 100).toFixed(2)))
  })
  it('zero-rated and exempt baskets carry no delivery VAT, the charge still counts in the total', () => {
    const b = saleBreakdown([{ unitPrice: 1000, quantity: 2, taxRate: 0 }], 500, 0, true)
    expect(b.deliveryTax).toBe(0)
    expect(b.total).toBe(2500)
  })
  it('VAT-inclusive prices: the 1,500 fee includes its VAT and the customer pays 1,500', () => {
    const b = saleBreakdown([{ unitPrice: 1075, quantity: 1, taxRate: 7.5, inclusive: true }], 1500, 0, true)
    expect(b.deliveryTax).toBe(104.65)
    expect(b.deliveryTaxIncluded).toBe(104.65)
    expect(b.delivery.shares).toEqual([1395.35])
    expect(b.total).toBe(2575)
  })
  it('an invoice raised before that keeps VAT on top', () => {
    const b = saleBreakdown([{ unitPrice: 1075, quantity: 1, taxRate: 7.5, inclusive: true }], 1500, 0, true, false)
    expect([b.deliveryTax, b.deliveryTaxIncluded, b.total]).toEqual([112.5, 0, 2687.5])
  })
  it('with the switch off the delivery carries no VAT (the old behaviour)', () => {
    const b = saleBreakdown([{ unitPrice: 1000, quantity: 2, taxRate: 7.5 }], 500, 0, false)
    expect(b.deliveryTax).toBe(0)
    expect(b.total).toBe(2650)
  })
  it('no delivery charge, no value to spread it over, or a negative charge give nothing', () => {
    expect(splitDelivery(0, [{ value: 100, rate: 7.5 }]).vat).toBe(0)
    expect(splitDelivery(100, []).vat).toBe(0)
    expect(splitDelivery(100, [{ value: 0, rate: 7.5 }]).vat).toBe(0)
    expect(splitDelivery(-5, [{ value: 100, rate: 7.5 }]).vat).toBe(0)
  })
})
