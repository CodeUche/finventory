/** Customer list and one customer. */
import { useState } from 'react'
import { Plus } from '@phosphor-icons/react/dist/csr/Plus'
import type { Customer } from '@/types'
import { request } from '../session'
import { go } from '../nav'
import { Busy, Failed, Screen, Search, useDebounced, useLoad } from '../ui'
import { KV, PagedList, Row, usePaged } from '../bits'
import { money } from '../format'
import { toKobo } from '@/lib/decimalMoney'

const owes = (c: Customer) => toKobo(c.outstanding_balance) > 0n

export function CustomerList() {
  const [search, setSearch] = useState('')
  const paged = usePaged<Customer>('/customers/', { search: useDebounced(search) })
  return (
    <Screen title="Customers">
      <Search value={search} onChange={setSearch} placeholder="Search name or phone" />
      <PagedList paged={paged} empty="No customers found." row={(c) => (
        <Row key={c.id} avatar={c.name} title={c.name} detail={c.phone || c.email || c.code}
          end={owes(c) ? <><span className="amt bad">{money(c.outstanding_balance)}</span><span className="cap">owes you</span></> : undefined}
          onClick={() => go({ name: 'customer', id: c.id })} />
      )} />
      <button className="fab" onClick={() => go({ name: 'add-customer' })}><Plus size={22} />Add customer</button>
    </Screen>
  )
}

export function CustomerView({ id }: { id: string }) {
  const { data: c, error, reload } = useLoad(`customer-${id}`, () => request<Customer>(`/customers/${id}/`))
  return (
    <Screen title="Customer" backButton noTabs>
      {error ? <Failed error={error} retry={reload} /> : !c ? <Busy /> : (
        <>
          <section className="card hero">
            <h2>{c.name}</h2>
            <div className="cap" style={{ marginTop: 8 }}>Owes you</div>
            <div className="v amt">{money(c.outstanding_balance)}</div>
          </section>
          <div className="card">
            {c.phone && <KV label="Phone" value={<a href={`tel:${c.phone}`}>{c.phone}</a>} />}
            {c.email && <KV label="Email" value={c.email} />}
            {c.address && <KV label="Address" value={c.address} />}
            <KV label="Credit limit" value={money(c.credit_limit)} />
            <KV label="Store credit" value={money(c.store_credit)} />
          </div>
          <button className="btn primary" onClick={() => go({ name: 'new-sale' })}>New sale</button>
        </>
      )}
    </Screen>
  )
}
