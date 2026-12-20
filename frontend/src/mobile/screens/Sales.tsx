/** Sales list and one invoice. */
import { useState } from 'react'
import { Plus } from '@phosphor-icons/react/dist/csr/Plus'
import type { PhoneInvoice } from '@/types/phone'
import { request, useLevel, useSession } from '../session'
import { toKobo } from '@/lib/decimalMoney'
import { koboText, netKobo } from '../saleTotal'
import { receiptText, shareReceipt } from '../receipt'
import { PAYABLE } from './RecordPayment'
import { go } from '../nav'
import { Busy, Chips, Failed, Screen, Search, toast, useDebounced, useLoad } from '../ui'
import { KV, PagedList, Row, StatusPill, usePaged } from '../bits'
import { day, money, qty } from '../format'

type Filter = '' | 'paid' | 'overdue'

export function SalesList() {
  const [search, setSearch] = useState('')
  const [status, setStatus] = useState<Filter>('')
  const full = useLevel() === 'full'
  const paged = usePaged<PhoneInvoice>('/sales/invoices/', { search: useDebounced(search), status, ordering: '-created_at' })
  return (
    <Screen title="Sales">
      <Search value={search} onChange={setSearch} placeholder="Search number or customer" />
      <Chips<Filter> options={[['', 'All'], ['paid', 'Paid'], ['overdue', 'Overdue']]} value={status} onChange={setStatus} />
      <PagedList paged={paged} empty="No sales found." row={(inv) => (
        <Row key={inv.id} title={inv.customer_name ?? 'Walk-in customer'} detail={`${inv.invoice_number} \u00b7 ${day(inv.issue_date)}`}
          end={<><span className="amt">{money(inv.total_amount)}</span><StatusPill status={inv.status} /></>}
          onClick={() => go({ name: 'invoice', id: inv.id })} />
      )} />
      {full && <button className="fab" onClick={() => go({ name: 'new-sale' })}><Plus size={22} />New sale</button>}
    </Screen>
  )
}

const METHOD: Record<string, string> = {
  cash: 'Cash', bank_transfer: 'Bank transfer', pos: 'Card (POS)', cheque: 'Cheque', credit: 'On credit', mixed: 'Mixed',
}

const TAX_STATUS: Record<string, string> = {
  submitted: 'Sent to the tax authority, waiting for approval.',
  cleared: 'Approved by the tax authority.',
  reported: 'Approved by the tax authority.',
  bypassed: 'Will be reported to the tax authority in the daily batch.',
  failed: 'Not yet accepted by the tax authority. Ask your accountant to check this in the Audity desktop app.',
}

export function InvoiceView({ id }: { id: string }) {
  const level = useLevel()
  const session = useSession()
  const [text, setText] = useState('')
  const { data: inv, error, reload } = useLoad(`invoice-${id}`, () => request<PhoneInvoice>(`/sales/invoices/${id}/`))
  async function share(sale: PhoneInvoice) {
    const body = receiptText(sale, session?.org?.name ?? '')
    const result = await shareReceipt(`Receipt ${sale.invoice_number}`, body)
    if (result === 'copied') toast('Receipt copied. Paste it into WhatsApp or a message. It clears from the clipboard in about a minute.')
    else if (result === 'show') setText(body)
  }

  return (
    <Screen title={inv?.invoice_number ?? 'Invoice'} backButton noTabs>
      {error ? <Failed error={error} retry={reload} /> : !inv ? <Busy /> : (
        <>
          <section className="card hero">
            <div className="cap">{inv.customer_name ?? 'Walk-in customer'} {'\u00b7'} {day(inv.issue_date)}</div>
            <div className="v amt">{money(inv.total_amount)}</div>
            <StatusPill status={inv.status} />
          </section>
          <div className="sec-h"><h2>Items</h2></div>
          <div className="card">
            {inv.items.map((item) => (
              <Row key={item.id} title={item.product_name} detail={`${qty(item.quantity)} x ${money(item.unit_price)}`}
                end={<span className="amt">{money(item.line_total)}</span>} />
            ))}
          </div>
          <div className="card">
            <KV label="Before tax" value={money(koboText(netKobo(inv.total_amount, inv.tax_amount)))} />
            <KV label="VAT" value={money(inv.tax_amount)} />
            <KV label="Total" value={money(inv.total_amount)} total />
            <KV label="Paid" value={money(inv.amount_paid)} />
            <KV label="Still to pay" value={money(inv.amount_due)} />
            <KV label="How" value={METHOD[inv.payment_method] ?? inv.payment_method} />
            {inv.due_date && <KV label="Due" value={day(inv.due_date)} />}
          </div>
          {inv.firs_status && TAX_STATUS[inv.firs_status] && <div className="note" role="status">{TAX_STATUS[inv.firs_status]}</div>}
          {inv.payments && inv.payments.length > 0 && (
            <>
              <div className="sec-h"><h2>Payments</h2></div>
              <div className="card">
                {inv.payments.map((p) => (
                  <Row key={p.id} title={METHOD[p.method] ?? p.method} detail={day(p.received_at)} end={<span className="amt">{money(p.amount)}</span>} />
                ))}
              </div>
            </>
          )}
          {inv.notes && <div className="card pad">{inv.notes}</div>}
          {level === 'full' && PAYABLE.includes(inv.status) && toKobo(inv.amount_due) > BigInt(0) && (
            <button className="btn primary" onClick={() => go({ name: 'record-payment', id: inv.id })}>Record payment</button>
          )}
          <button className="btn outline" onClick={() => void share(inv)}>Share receipt</button>
          {text && (
            <div className="stack">
              <p className="cap">Press and hold the text to copy it, then paste it into WhatsApp or a message.</p>
              <textarea className="inp" readOnly rows={10} value={text} aria-label="Receipt text" onFocus={(e) => e.currentTarget.select()} />
            </div>
          )}
          {level === 'view' && <p className="cap">Recording a payment needs Full phone access.</p>}
          <p className="cap">Corrections and cancelling a sale are done in the Audity desktop app.</p>
        </>
      )}
    </Screen>
  )
}
