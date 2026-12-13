import { describe, it, expect } from 'vitest'
import { safeNextPath } from '@/lib/safeNext'
import { applyPrintStyles, BLANK_MARGIN_BOXES } from '@/lib/printDoc'
import { buildStoreCreditReceiptHtml, type StoreCreditReceipt } from '@/lib/storeCreditReceipt'

describe('?next= after sign-in', () => {
  it('keeps a path inside the app', () => {
    expect(safeNextPath('/accept-invite/abc123')).toBe('/accept-invite/abc123')
    expect(safeNextPath('/settings?tab=team')).toBe('/settings?tab=team')
  })

  it.each([
    null, '', 'dashboard', 'https://evil.example/x', '//evil.example', '/\\evil.example',
    '/\t/evil.example', '/\n/evil.example', 'javascript:alert(1)',
  ])('refuses %j', (next) => {
    expect(safeNextPath(next)).toBeNull()
  })
})

describe('print documents leave no room for the browser header and footer', () => {
  it('the A4 store credit receipt claims its page margin', () => {
    const r = { receipt_number: 'SC-1', business_name: 'B', amount: '1.00', balance_after: '1.00' } as StoreCreditReceipt
    expect(buildStoreCreditReceiptHtml(r, 'a4')).toContain(BLANK_MARGIN_BOXES)
    expect(buildStoreCreditReceiptHtml(r, '80mm')).toContain('margin:0')
  })

  it('falls back to a zero page margin where margin boxes are not understood', () => {
    const added: string[] = []
    class Sheet { replaceSync(css: string) { added.push(css) } }
    const win = {
      CSSStyleSheet: Sheet,
      document: { adoptedStyleSheets: [] as unknown[], querySelectorAll: () => [{ textContent: '@page{margin:18mm}' }] },
    } as unknown as Window
    applyPrintStyles(win, '18mm')
    expect(added).toEqual(['@page{margin:18mm}', '@page{margin:0}@media print{body{padding:18mm}}'])
  })
})
