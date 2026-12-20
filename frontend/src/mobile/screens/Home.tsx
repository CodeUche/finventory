/** Today at a glance. Each figure loads on its own, so one blocked report does not blank the screen. */
import { Plus } from '@phosphor-icons/react/dist/csr/Plus'
import { Receipt } from '@phosphor-icons/react/dist/csr/Receipt'
import { UserPlus } from '@phosphor-icons/react/dist/csr/UserPlus'
import { Package } from '@phosphor-icons/react/dist/csr/Package'
import { Wallet } from '@phosphor-icons/react/dist/csr/Wallet'
import type { StockItem } from '@/types'
import type { ArAging, PhoneInvoice, SalesPeriodRow } from '@/types/phone'
import { list, request, useSession } from '../session'
import { go, replace } from '../nav'
import { Busy, Failed, Screen, useLoad } from '../ui'
import { Row, StatusPill } from '../bits'
import { day, money, todayIso } from '../format'

export default function Home() {
  const session = useSession()
  const today = todayIso()
  const sales = useLoad('home-sales', () => request<SalesPeriodRow[]>('/reports/sales/', { params: { date_from: today, date_to: today } }))
  const owed = useLoad('home-owed', () => request<ArAging>('/reports/ar-aging/'))
  const low = useLoad('home-low', () => list<StockItem>('/inventory/products/low-stock/'))
  const recent = useLoad('home-recent', () => list<PhoneInvoice>('/sales/invoices/', { page_size: 5, ordering: '-created_at' }))
  const todayRow = Array.isArray(sales.data) ? sales.data.find((r) => r.period === today) : undefined

  return (
    <Screen title={session?.org?.name ?? 'Home'} sub={`Hello, ${session?.user.first_name || 'there'}`}>
      <section className="card hero">
        <div className="cap">Sales today</div>
        <div className="v amt">{sales.data ? money(String(todayRow?.total_revenue ?? 0)) : sales.loading ? '...' : 'Not shown'}</div>
        <div className="cap">{sales.data ? `${todayRow?.invoice_count ?? 0} sale${todayRow?.invoice_count === 1 ? '' : 's'}` : sales.error}</div>
      </section>
      <div className="tiles">
        <section className="card tile">
          <span className="cap">Customers owe you</span>
          <span className="v amt">{owed.data ? money(String(owed.data.total_outstanding)) : owed.loading ? '...' : 'Not shown'}</span>
        </section>
        <button type="button" className="card tile" onClick={() => replace({ name: 'stock' })}>
          <span className="cap">Items low in stock</span>
          <span className="v">{low.data ? low.data.count : low.loading ? '...' : 'Not shown'}</span>
        </button>
      </div>
      <div className="quick">
        <button onClick={() => go({ name: 'new-sale' })}><span className="q"><Receipt size={26} /></span>New sale</button>
        <button onClick={() => go({ name: 'add-customer' })}><span className="q"><UserPlus size={26} /></span>Add customer</button>
        <button onClick={() => go({ name: 'add-product' })}><span className="q"><Package size={26} /></span>Add product</button>
        <button onClick={() => go({ name: 'add-expense' })}><span className="q"><Wallet size={26} /></span>Add expense</button>
      </div>
      <div className="sec-h">
        <h2>Recent sales</h2>
        <button className="linkbtn" onClick={() => replace({ name: 'sales' })}>See all</button>
      </div>
      {recent.error ? <Failed error={recent.error} retry={recent.reload} /> : !recent.data ? <Busy /> : recent.data.results.length === 0 ? (
        <div className="empty">No sales yet.</div>
      ) : (
        <div className="card">
          {recent.data.results.map((inv) => (
            <Row key={inv.id} title={inv.customer_name ?? 'Walk-in customer'} detail={`${inv.invoice_number} \u00b7 ${day(inv.issue_date)}`}
              end={<><span className="amt">{money(inv.total_amount)}</span><StatusPill status={inv.status} /></>}
              onClick={() => go({ name: 'invoice', id: inv.id })} />
          ))}
        </div>
      )}
      <button className="fab" onClick={() => go({ name: 'new-sale' })}><Plus size={22} />New sale</button>
    </Screen>
  )
}
