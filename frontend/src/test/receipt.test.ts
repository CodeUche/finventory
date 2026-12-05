import { describe, it, expect } from 'vitest'
import {
  buildReceiptHtml,
  code128Svg,
  invoiceItemsToReceipt,
  RECEIPT_TEMPLATES,
  type ReceiptData,
  type ReceiptTemplate,
} from '@/lib/receipt'

const base: ReceiptData = {
  merchant: 'McEva International',
  address: '14 Admiralty Way, Lekki\nLagos',
  phone: '0803 000 0000',
  tin: '12345678-0001',
  invoiceNumber: 'INV-8354-000008',
  date: '18/08/2026',
  cashier: 'Ada Okafor',
  customer: 'I K C Uzoukwu Global Concepts',
  lines: [
    { name: 'DON JULIO 1942', qty: 100, unit_price: 950000, line_total: 95000000 },
    { name: 'HENNESSY VS 750ML', qty: 12, unit_price: 85000, line_total: 1020000 },
  ],
  subtotal: 96020000,
  tax: 7201500,
  total: 103221500,
}

describe('receipt money formatting', () => {
  it('drops a trailing .00 — a whole-naira total prints without decimals', () => {
    const html = buildReceiptHtml(base)
    expect(html).toContain('95,000,000')
    expect(html).not.toContain('95,000,000.00')
    expect(html).toContain('103,221,500')
    expect(html).not.toContain('103,221,500.00')
  })

  it('keeps real kobo, and pads it to two places', () => {
    const html = buildReceiptHtml({
      ...base,
      lines: [{ name: 'SACHET', qty: 3, unit_price: 411.5, line_total: 1234.5 }],
      subtotal: 1234.5, tax: 0, total: 1234.56,
    })
    expect(html).toContain('1,234.50')
    expect(html).toContain('1,234.56')
  })

  it('never pads a whole quantity, but keeps a fractional one', () => {
    const html = buildReceiptHtml({
      ...base,
      lines: [
        { name: 'CRATE', qty: 100, unit_price: 1, line_total: 100 },
        { name: 'RICE (KG)', qty: 1.5, unit_price: 2, line_total: 3 },
      ],
    })
    expect(html).toContain('100 ×')
    expect(html).not.toContain('100.00 ×')
    expect(html).toContain('1.5 ×')
  })
})

describe('receipt sign-off', () => {
  it('names the user who recorded the sale directly above Powered by Audity', () => {
    const html = buildReceiptHtml(base)
    const servedAt = html.indexOf('Served by Ada Okafor')
    const poweredAt = html.indexOf('Powered by Audity')
    expect(servedAt).toBeGreaterThan(-1)
    expect(poweredAt).toBeGreaterThan(servedAt)
  })

  it('does not repeat the operator in the header', () => {
    // Exactly one mention, and it is the sign-off.
    const html = buildReceiptHtml(base)
    expect(html.match(/Ada Okafor/g)).toHaveLength(1)
  })

  it('uses the caller-supplied label, so an invoice reads "Raised by"', () => {
    const html = buildReceiptHtml({ ...base, cashierLabel: 'Raised by' })
    expect(html).toContain('Raised by Ada Okafor')
    expect(html).not.toContain('Served by')
  })

  it('omits the line entirely when no user is known', () => {
    const html = buildReceiptHtml({ ...base, cashier: undefined })
    expect(html).not.toContain('Served by')
    expect(html).toContain('Powered by Audity')
  })
})

describe('receipt content', () => {
  it('labels the columns Price and Total, never Description or Cost', () => {
    const html = buildReceiptHtml({ ...base, template: 'detailed' })
    expect(html).toContain('>Price<')
    expect(html).toContain('>Total<')
    expect(html).not.toContain('Description')
    expect(html).not.toContain('>Cost<')
  })

  it('prints the profile address, one line per entered line', () => {
    const html = buildReceiptHtml(base)
    expect(html).toContain('14 Admiralty Way, Lekki')
    expect(html).toContain('Lagos')
  })

  it('carries no e-mail capture footer on any template', () => {
    for (const t of RECEIPT_TEMPLATES) {
      const html = buildReceiptHtml({ ...base, template: t.value })
      expect(html.toLowerCase(), t.value).not.toContain('mailing list')
      expect(html.toLowerCase(), t.value).not.toContain('e-mail')
    }
  })

  it('escapes merchant-controlled text rather than injecting it as markup', () => {
    const html = buildReceiptHtml({ ...base, merchant: '<script>alert(1)</script>' })
    expect(html).not.toContain('<script>alert(1)</script>')
    expect(html).toContain('&lt;script&gt;')
  })

  it('renders every advertised template without throwing', () => {
    for (const t of RECEIPT_TEMPLATES) {
      const html = buildReceiptHtml({ ...base, template: t.value })
      expect(html, t.value).toContain('103,221,500')
      expect(html, t.value).toContain('McEva International')
    }
  })

  it('falls back to compact for an unknown template rather than rendering nothing', () => {
    const html = buildReceiptHtml({ ...base, template: 'nope' as ReceiptTemplate })
    expect(html).toContain('103,221,500')
  })
})

describe('code 128 barcode', () => {
  it('encodes an invoice number as bars', () => {
    const svg = code128Svg('INV-8354-000008')
    expect(svg).toContain('<svg')
    expect(svg).toContain('<rect')
  })

  it('emits nothing rather than an unscannable symbol for out-of-range input', () => {
    // Outside printable ASCII, which Code 128B cannot represent.
    expect(code128Svg('INV—8354')).toBe('')
    expect(code128Svg('')).toBe('')
  })

  it('produces a different symbol for a different reference', () => {
    expect(code128Svg('INV-0001')).not.toBe(code128Svg('INV-0002'))
  })

  it('only appears on the barcode template', () => {
    expect(buildReceiptHtml({ ...base, template: 'shop_barcode' })).toContain('class="bc"')
    expect(buildReceiptHtml({ ...base, template: 'compact' })).not.toContain('class="bc"')
  })
})

const LOGO = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=='

describe('sales receipt template', () => {
  const sale: ReceiptData = {
    ...base,
    template: 'sales_receipt',
    time: '14:30',
    logoDataUrl: LOGO,
    lines: [
      { name: 'Bulmers Original', qty: 1, unit_price: '4.00', line_total: '4.00', gross_total: '4.00' },
      { name: 'Bulmers Pear', qty: 1, unit_price: '4.00', line_total: '3.50', gross_total: '4.00', discount: '0.50' },
    ],
    subtotal: '8.00', discount: '3.50', transactionDiscount: '3.00', tax: '0', total: '4.50',
    payments: [{ method: 'cash', amount: '4.50' }],
    amountTendered: '5.00', change: '0.50',
  }

  it('carries every block of the sample slip', () => {
    const html = buildReceiptHtml(sale)
    for (const t of ['SALES RECEIPT', 'Qty', 'Item Description', 'Price', '2x Items Sold', 'Sub Total:',
      'Line Discount:', 'Transaction Discount:', 'Discount Total:', 'Total:', 'Tendered Total:', 'Change:', 'THANK YOU']) {
      expect(html, t).toContain(t)
    }
    expect(html).toContain('class="bc full"')
    // footer: receipt number, date, time, cashier
    expect(html).toMatch(/INV-8354-000008<\/span><span[^>]*>18\/08\/2026 14:30<\/span><span[^>]*>Ada Okafor<\/span>/)
  })

  it('shows a discount row under a discounted line only', () => {
    const html = buildReceiptHtml(sale)
    expect(html.match(/class="dsc"/g)).toHaveLength(1)
  })

  it('never invents discount rows when the sale has none', () => {
    const html = buildReceiptHtml({ ...sale, discount: undefined, transactionDiscount: undefined,
      lines: sale.lines.map((l) => ({ ...l, discount: undefined })) })
    expect(html).not.toContain('Discount Total')
    expect(html).not.toContain('Line Discount')
    expect(html).not.toContain('YOU SAVED')
  })

  it('with only a total discount, prints just Discount Total', () => {
    const html = buildReceiptHtml({ ...sale, transactionDiscount: undefined,
      lines: sale.lines.map((l) => ({ ...l, discount: undefined })) })
    expect(html).toContain('Discount Total:')
    expect(html).not.toContain('Line Discount:')
  })

  it('counts items sold from the quantities', () => {
    const html = buildReceiptHtml({ ...sale, lines: [{ ...sale.lines[0], qty: 3 }, { ...sale.lines[1], qty: 2 }] })
    expect(html).toContain('5x Items Sold')
  })

  it('uses the merchant closing note in place of THANK YOU', () => {
    const html = buildReceiptHtml({ ...sale, footerNote: 'Returns within 7 days' })
    expect(html).toContain('Returns within 7 days')
  })
})

describe('receipt logo', () => {
  it('shows the logo on every template when present', () => {
    for (const t of RECEIPT_TEMPLATES) {
      const html = buildReceiptHtml({ ...base, template: t.value, logoDataUrl: LOGO })
      expect(html, t.value).toContain(`<img class="logo`)
    }
  })

  it('leaves no logo element, and so no gap, when there is none', () => {
    for (const t of RECEIPT_TEMPLATES) {
      for (const logoDataUrl of [undefined, null, '']) {
        const html = buildReceiptHtml({ ...base, template: t.value, logoDataUrl })
        expect(html, t.value).not.toContain('<img class="logo')
        expect(html, t.value).toContain('McEva International')
      }
    }
  })
})

describe('black and white only', () => {
  it('uses no colour other than #000 and #fff on any template', () => {
    for (const t of RECEIPT_TEMPLATES) {
      const html = buildReceiptHtml({ ...base, template: t.value, logoDataUrl: LOGO })
      const colours = html.match(/#[0-9a-fA-F]{3,8}\b/g) ?? []
      for (const c of colours) expect(['#000', '#fff'], `${t.value} ${c}`).toContain(c.toLowerCase())
      expect(html, t.value).not.toMatch(/rgba?\(|hsla?\(/)
      expect(html, t.value).not.toMatch(/(?<![-\w])color:(?!\s*(#000|#fff)\b)/)
    }
  })
})

describe('every template', () => {
  it('escapes customer, cashier, line and website text', () => {
    for (const t of RECEIPT_TEMPLATES) {
      const html = buildReceiptHtml({
        ...base, template: t.value, website: '<b>x</b>', customer: '<i>c</i>', cashier: '<u>k</u>',
        lines: [{ name: '<s>item</s>', qty: 1, unit_price: 1, line_total: 1 }],
      })
      expect(html, t.value).not.toMatch(/<(b|i|u|s)>(x|c|k|item)</)
    }
  })

  it('names the cashier exactly once', () => {
    for (const t of RECEIPT_TEMPLATES) {
      const html = buildReceiptHtml({ ...base, template: t.value })
      expect(html.match(/Ada Okafor/g), t.value).toHaveLength(1)
    }
  })

  it('prints YOU SAVED only when a real discount exists', () => {
    expect(buildReceiptHtml({ ...base, template: 'classic_cash', discount: '500' })).toContain('YOU SAVED 500')
    expect(buildReceiptHtml({ ...base, template: 'classic_cash' })).not.toContain('YOU SAVED')
  })

  it('asks for a signature only on a card payment', () => {
    const card = buildReceiptHtml({ ...base, template: 'classic_cash', payments: [{ method: 'pos', amount: 1 }] })
    expect(card).toContain("CUSTOMER'S SIGNATURE REQUIRED")
    expect(buildReceiptHtml({ ...base, template: 'classic_cash' })).not.toContain('SIGNATURE')
  })

  it('shows the website feedback block only when the business has a website', () => {
    expect(buildReceiptHtml({ ...base, template: 'branded', website: 'www.mceva.ng' })).toContain('How did we do?')
    expect(buildReceiptHtml({ ...base, template: 'branded' })).not.toContain('How did we do?')
  })
})

describe('CSP-safe styling (desktop blocks <style> elements)', () => {
  it('carries every layout rule as style attributes, so no <style> block is needed', () => {
    for (const t of RECEIPT_TEMPLATES) {
      const html = buildReceiptHtml({ ...base, template: t.value, logoDataUrl: LOGO })
      // The only <style> left is the page size; nothing else depends on it.
      const blocks = html.match(/<style[\s\S]*?<\/style>/g) ?? []
      expect(blocks.length, t.value).toBe(1)
      expect(blocks[0], t.value).toMatch(/^<style>@page[^}]*}<\/style>$/)
      expect(html, t.value).toMatch(/<body style="[^"]*font-family:[^"]*Roboto[^"]*"/)
      expect(html, t.value).toMatch(/<body style="[^"]*width: 80mm/)
      expect(html, t.value).toMatch(/<img class="logo[^>]*style="[^"]*max-width/)
      expect(html, t.value).toMatch(/class="rule" style="[^"]*border-top/)
    }
  })

  it('every template yields a non-empty preview page, with or without a logo', () => {
    for (const t of RECEIPT_TEMPLATES) {
      for (const logoDataUrl of [LOGO, null]) {
        const html = buildReceiptHtml({ ...base, template: t.value, logoDataUrl })
        expect(html.length, t.value).toBeGreaterThan(500)
        expect(html, t.value).toContain('McEva International')
      }
    }
  })
})

describe('re-print line mapping', () => {
  it('gives Price = qty x unit price and the saved line discount', () => {
    const { lines, taxIncluded } = invoiceItemsToReceipt([
      { product_name: 'A', quantity: '2.00', unit_price: '1000.00', line_total: '1800.00', discount_amount: '200.00', tax_amount: '0.00' },
      { product_name: 'B', quantity: '1.00', unit_price: '500.00', line_total: '500.00', discount_amount: '0.00', tax_amount: '0.00' },
    ])
    expect(lines[0].gross_total).toBe('2000.00')
    expect(lines[0].discount).toBe('200.00')
    expect(lines[1].discount).toBeUndefined()
    expect(taxIncluded).toBe(0)
  })

  it('finds VAT sitting inside inclusive prices, and not VAT added on top', () => {
    const { taxIncluded } = invoiceItemsToReceipt([
      // inclusive: total = price - discount, tax is inside it
      { product_name: 'I', quantity: '1', unit_price: '1000.00', line_total: '900.00', discount_amount: '100.00', tax_amount: '62.79' },
      // exclusive: total = price + tax
      { product_name: 'E', quantity: '1', unit_price: '1000.00', line_total: '1075.00', discount_amount: '0.00', tax_amount: '75.00' },
    ])
    expect(taxIncluded).toBe(62.79)
  })
})

describe('VAT shown honestly', () => {
  const inc: ReceiptData = {
    ...base, subtotal: '6650.00', discount: '665.00', tax: '438.75', taxIncluded: '135.00', total: '6288.75',
  }
  it('adds only the VAT that is on top, and labels the included part as information', () => {
    for (const t of RECEIPT_TEMPLATES) {
      {
        const html = buildReceiptHtml({ ...inc, template: t.value })
        expect(html, t.value).toContain('303.75')
        expect(html, t.value).not.toContain('438.75')
        expect(html, t.value).toContain('VAT included in total')
        expect(html, t.value).toContain('135')
      }
    }
  })
  it('prints no included-VAT line when none is inside the prices', () => {
    expect(buildReceiptHtml({ ...base, template: 'sales_receipt' })).not.toContain('VAT included')
  })
})

describe('receipt delivery rows: Subtotal + VAT + Delivery + VAT on delivery = Total in every layout', () => {
  // goods 1,000 + 75 VAT, delivery 100 + 7.50 VAT: tax holds BOTH VATs (82.50), the total is 1,182.50
  const withDelivery: ReceiptData = {
    ...base, subtotal: 1000, tax: 82.5, delivery: 100, deliveryTax: 7.5, total: 1182.5,
    lines: [{ name: 'Taxed goods', qty: 1, unit_price: 1000, line_total: 1075 }],
  }
  for (const t of RECEIPT_TEMPLATES.map((x) => x.value) as ReceiptTemplate[]) {
    it(`${t}: goods VAT 75, Delivery 100, VAT on delivery 7.50`, () => {
      const text = buildReceiptHtml({ ...withDelivery, template: t }).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ')
      expect(text).toMatch(/VAT:? 75\b/)
      expect(text).toMatch(/Delivery:? 100\b/)
      expect(text).toMatch(/VAT on delivery:? 7\.50\b/)
      expect(text).toContain('1,182.50')
      expect(text).not.toMatch(/VAT:? 82\.50/)       // the delivery VAT is not folded into the VAT row
    })
  }
  it('a sale with no delivery prints no delivery rows', () => {
    const text = buildReceiptHtml({ ...base, template: 'standard' as ReceiptTemplate }).replace(/<[^>]+>/g, ' ')
    expect(text).not.toContain('Delivery')
  })
})
