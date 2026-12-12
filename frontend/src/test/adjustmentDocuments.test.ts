/** The "discount or extra charge on goods" has its own row on the PDF and the receipt, so the rows add up. */
import { describe, it, expect, vi } from 'vitest'
import { buildReceiptHtml, type ReceiptData } from '@/lib/receipt'

const text: string[] = []
vi.mock('jspdf', () => ({
  jsPDF: class {
    internal = { pageSize: { getWidth: () => 210, getHeight: () => 297 } }
    constructor() {
      return new Proxy(this, {
        get: (t, k) => {
          if (k in t) return (t as Record<string | symbol, unknown>)[k]
          if (k === 'text') return (s: string | string[]) => { text.push(...[s].flat()) }
          if (k === 'getTextWidth') return () => 10
          if (k === 'output') return () => new Blob()
          if (k === 'then') return undefined
          if (k === 'lastAutoTable') return { finalY: 100 }
          return () => undefined
        },
      })
    }
  },
}))
vi.mock('jspdf-autotable', () => ({ default: vi.fn() }))
vi.mock('@/lib/pdfUtils', async (orig) => ({
  ...(await orig<typeof import('@/lib/pdfUtils')>()),
  applyDocHeader: () => 40, addDocFooter: () => undefined,
}))

import { buildInvoicePDF } from '@/lib/invoicePdf'

const pdfRows = async (adjustment: string, total: string, tax: string) => {
  text.length = 0
  URL.createObjectURL = vi.fn(() => 'blob:x')
  await buildInvoicePDF({
    invoice_number: 'INV-1', issue_date: '2026-12-01', payment_method: 'credit', status: 'credit', items: [],
    subtotal: '1000.00', discount_amount: '0', tax_amount: tax, adjustment_amount: adjustment,
    total_amount: total, amount_paid: '0', amount_due: total,
  } as never, 'Acme')
  return text.join('|')
}

describe('invoice PDF', () => {
  it('shows an extra charge before VAT', async () => {
    const out = await pdfRows('100.0000', '1182.50', '82.50')
    expect(out).toMatch(/Extra charge\|[^|]*100\.00\|Tax \/ VAT\|[^|]*82\.50/)
  })
  it('shows a discount before VAT', async () => {
    const out = await pdfRows('-100.0000', '967.50', '67.50')
    expect(out).toMatch(/Discount\|- [^|]*100\.00\|Tax \/ VAT/)
  })
})

describe('printed receipt', () => {
  const base = {
    merchant: 'Acme', invoiceNumber: 'INV-1', date: '2026-12-01', lines: [], subtotal: '1000.00',
    tax: '82.50', total: '1182.50', adjustment: '100.00', payments: [],
  }
  for (const template of ['compact', 'detailed', 'branded', 'sales_receipt', 'classic_cash', 'shop_barcode', 'stay_folio']) {
    it(`${template}: has the extra charge row`, () => {
      expect(buildReceiptHtml({ ...base, template } as unknown as ReceiptData)).toContain('Extra charge')
    })
  }
})

describe('Returns line after a return', () => {
  it('invoice PDF shows Returns between the total and what was paid', async () => {
    text.length = 0
    URL.createObjectURL = vi.fn(() => 'blob:x')
    await buildInvoicePDF({
      invoice_number: 'INV-2', issue_date: '2026-12-01', payment_method: 'credit', status: 'partially_paid', items: [],
      subtotal: '1000.00', discount_amount: '0', tax_amount: '75.00', adjustment_amount: '0',
      total_amount: '1075.00', returns_amount: '537.50', amount_paid: '300.00', amount_due: '237.50',
    } as never, 'Acme')
    expect(text.join('|')).toMatch(/Invoice Total\|[^|]*1,075\.00\|Returns\|- [^|]*537\.50\|Amount Tendered/)
  })
  for (const template of ['compact', 'detailed', 'branded', 'sales_receipt', 'classic_cash', 'shop_barcode', 'stay_folio']) {
    it(`${template}: receipt prints the Returns line, and none when there is no return`, () => {
      const base = { merchant: 'Acme', invoiceNumber: 'INV-2', date: '2026-12-01', lines: [], subtotal: '1000.00', tax: '75.00', total: '1075.00', payments: [], template }
      expect(buildReceiptHtml({ ...base, returns: '537.50' } as unknown as ReceiptData)).toContain('Returns')
      expect(buildReceiptHtml(base as unknown as ReceiptData)).not.toContain('Returns')
    })
  }
})
