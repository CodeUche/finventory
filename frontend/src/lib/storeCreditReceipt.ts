/** The store credit receipt (SC-0007): A4 page or 80mm till roll. Pure markup, printed from a hidden frame. */
export interface StoreCreditReceipt {
  receipt_number: string
  date: string
  business_name: string
  customer_name: string
  customer_code?: string
  customer_phone?: string
  amount: string
  method: string
  reference?: string
  note?: string
  balance_after: string
  recorded_by?: string
  currency?: string
}

export type ReceiptPaper = 'a4' | '80mm'

const esc = (s: unknown) =>
  String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c] as string))

const money = (v: string, cur = 'NGN') => {
  const n = Number(v)
  return `${cur} ${(Number.isFinite(n) ? n : 0).toLocaleString('en-NG', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

const METHOD: Record<string, string> = { cash: 'Cash', bank_transfer: 'Bank transfer', card: 'Card / POS' }

export function buildStoreCreditReceiptHtml(r: StoreCreditReceipt, paper: ReceiptPaper): string {
  const cur = r.currency || 'NGN'
  const rows: [string, string][] = [
    ['Customer', r.customer_name + (r.customer_code ? ` (${r.customer_code})` : '')],
    ['Date', r.date],
    ['Paid by', METHOD[r.method] ?? r.method],
  ]
  if (r.reference) rows.push(['Reference', r.reference])
  if (r.note) rows.push(['Note', r.note])
  if (r.recorded_by) rows.push(['Recorded by', r.recorded_by])
  const thermal = paper === '80mm'
  const body = `
    <h1>${esc(r.business_name)}</h1>
    <h2>Store credit receipt ${esc(r.receipt_number)}</h2>
    <table>${rows.map(([k, v]) => `<tr><td class="k">${esc(k)}</td><td>${esc(v)}</td></tr>`).join('')}</table>
    <p class="big">Credit added: ${esc(money(r.amount, cur))}</p>
    <p class="bal">New store credit balance: ${esc(money(r.balance_after, cur))}</p>
    <p class="fine">This credit can be used on a future purchase. It is not cash.</p>`
  const css = thermal
    ? `@page{size:80mm auto;margin:0}body{width:72mm;margin:0 auto;padding:4mm 0;font:12px Roboto,Arial,sans-serif;color:#000}h1{font-size:15px;text-align:center;margin:0 0 2mm}h2{font-size:12px;text-align:center;margin:0 0 3mm}`
    : `@page{size:A4;margin:18mm}body{max-width:170mm;margin:0 auto;font:14px Roboto,Arial,sans-serif;color:#000}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:0 0 14px}`
  return `<!doctype html><html><head><meta charset="utf-8"><title>${esc(r.receipt_number)}</title><style>${css}
table{width:100%;border-collapse:collapse;margin:8px 0}td{padding:3px 0;vertical-align:top}.k{color:#444;width:34%}
.big{font-size:${thermal ? 14 : 18}px;font-weight:700;margin:10px 0 2px}.bal{margin:0 0 8px}.fine{font-size:11px;color:#444}</style></head><body>${body}</body></html>`
}

export function printStoreCreditReceipt(r: StoreCreditReceipt, paper: ReceiptPaper): void {
  const frame = document.createElement('iframe')
  frame.setAttribute('aria-hidden', 'true')
  frame.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0;'
  document.body.appendChild(frame)
  const cleanup = () => { if (frame.parentNode) frame.parentNode.removeChild(frame) }
  frame.onload = () => {
    try {
      frame.contentWindow?.addEventListener('afterprint', () => window.setTimeout(cleanup, 500))
      frame.contentWindow?.focus()
      frame.contentWindow?.print()
    } finally { window.setTimeout(cleanup, 120_000) }
  }
  const doc = frame.contentDocument
  if (!doc) { cleanup(); return }
  doc.open(); doc.write(buildStoreCreditReceiptHtml(r, paper)); doc.close()
}
