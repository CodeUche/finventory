/** Sales list and one invoice. */
import { useState } from 'react'
import { Plus } from '@phosphor-icons/react/dist/csr/Plus'
import type { PhoneInvoice } from '@/types/phone'
import { request, useLevel } from '../session'
import { go } from '../nav'
import { Busy, Chips, Failed, Screen, Search, useDebounced, useLoad } from '../ui'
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

export function InvoiceView({ id }: { id: string }) {
  const { data: inv, error, reload } = useLoad(`invoice-${id}`, () => request<PhoneInvoice>(`/sales/invoices/${id}/`))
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
            <KV label="Before tax" value={money(inv.subtotal)} />
            <KV label="VAT" value={money(inv.tax_amount)} />
            <KV label="Total" value={money(inv.total_amount)} total />
            <KV label="Paid" value={money(inv.amount_paid)} />
            <KV label="Still to pay" value={money(inv.amount_due)} />
            <KV label="How" value={METHOD[inv.payment_method] ?? inv.payment_method} />
            {inv.due_date && <KV label="Due" value={day(inv.due_date)} />}
          </div>
          {inv.notes && <div className="card pad">{inv.notes}</div>}
        </>
      )}
    </Screen>
  )
}
