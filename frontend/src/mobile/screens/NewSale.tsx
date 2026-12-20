/** New sale: pick items, maybe a customer, how it was paid, then save. */
import { useState } from 'react'
import { Minus } from '@phosphor-icons/react/dist/csr/Minus'
import { Plus } from '@phosphor-icons/react/dist/csr/Plus'
import { X } from '@phosphor-icons/react/dist/csr/X'
import type { Customer, Invoice, Warehouse } from '@/types'
import type { PhoneProduct } from '@/types/phone'
import { list, request } from '../session'
import { replace } from '../nav'
import { Chips, Screen, Search, toast, useDebounced, useLoad } from '../ui'
import { KV, PagedList, Row, usePaged } from '../bits'
import { useSaver } from '../save'
import { money, qty } from '../format'
import { koboText, scaled, totalKobo, type Line } from '../saleTotal'

type Method = 'cash' | 'bank_transfer' | 'pos' | 'credit'
interface Entry { product: PhoneProduct; quantity: string }

const toLine = (e: Entry): Line => ({
  quantity: e.quantity,
  unitPrice: e.product.selling_price,
  vatRate: e.product.vat_rate ?? '0',
  inclusive: e.product.tax_type === 'inclusive',
})

function ProductPicker({ onPick, onClose }: { onPick: (p: PhoneProduct) => void; onClose: () => void }) {
  const [search, setSearch] = useState('')
  const paged = usePaged<PhoneProduct>('/inventory/products/', { slim: '1', is_active: 'true', search: useDebounced(search) })
  return (
    <Screen title="Add item" backButton={false} noTabs action={<button className="ibtn" aria-label="Close" onClick={onClose}><X size={24} /></button>}>
      <Search value={search} onChange={setSearch} placeholder="Search name, code or barcode" />
      <PagedList paged={paged} empty="No products found." row={(p) => (
        <Row key={p.id} avatar={p.name} title={p.name} detail={p.total_stock === undefined ? p.sku : `${qty(p.total_stock)} in stock`}
          end={<span className="amt">{money(p.selling_price)}</span>} onClick={() => onPick(p)} />
      )} />
    </Screen>
  )
}

function CustomerPicker({ onPick, onClose }: { onPick: (c: Customer | null) => void; onClose: () => void }) {
  const [search, setSearch] = useState('')
  const paged = usePaged<Customer>('/customers/', { search: useDebounced(search) })
  return (
    <Screen title="Pick customer" backButton={false} noTabs action={<button className="ibtn" aria-label="Close" onClick={onClose}><X size={24} /></button>}>
      <Search value={search} onChange={setSearch} placeholder="Search name or phone" />
      <button className="btn outline" onClick={() => onPick(null)}>Walk-in customer (no name)</button>
      <PagedList paged={paged} empty="No customers found." row={(c) => (
        <Row key={c.id} avatar={c.name} title={c.name} detail={c.phone || c.code} onClick={() => onPick(c)} />
      )} />
    </Screen>
  )
}

export default function NewSale() {
  const [entries, setEntries] = useState<Entry[]>([])
  const [customer, setCustomer] = useState<Customer | null>(null)
  const [method, setMethod] = useState<Method>('cash')
  const [picker, setPicker] = useState<'item' | 'customer' | null>(null)
  const [note, setNote] = useState('')
  const stores = useLoad('sale-warehouses', () => list<Warehouse>('/inventory/warehouses/'))
  const saver = useSaver()
  const store = stores.data?.results.find((w) => w.is_default) ?? stores.data?.results[0]
  const total = totalKobo(entries.map(toLine))

  function add(p: PhoneProduct) {
    setEntries((list0) => list0.some((e) => e.product.id === p.id)
      ? list0.map((e) => e.product.id === p.id ? { ...e, quantity: String(Number(e.quantity) + 1) } : e)
      : [...list0, { product: p, quantity: '1' }])
    setPicker(null)
  }
  const setQty = (id: string, quantity: string) => setEntries((l) => l.map((e) => e.product.id === id ? { ...e, quantity } : e))
  const remove = (id: string) => setEntries((l) => l.filter((e) => e.product.id !== id))

  async function save() {
    if (!entries.length) return saver.setError('Add at least one item.')
    if (entries.some((e) => scaled(e.quantity, 2) <= BigInt(0) || !/^\d{1,8}(\.\d{1,2})?$/.test(e.quantity))) {
      return saver.setError('Check the quantities. Each one must be more than zero.')
    }
    if (!store) return saver.setError('No store found for this business. Ask your Audity contact for help.')
    if (method === 'credit' && !customer) return saver.setError('Pick a customer to sell on credit.')
    const due = new Date(Date.now() + 14 * 86_400_000)
    const dueText = `${due.getFullYear()}-${String(due.getMonth() + 1).padStart(2, '0')}-${String(due.getDate()).padStart(2, '0')}`
    let id = ''
    const done = await saver.run('Save a sale', async (idempotencyKey) => {
      const inv = await request<Invoice>('/sales/invoices/', {
        method: 'POST',
        idempotencyKey,
        body: {
          warehouse_id: store.id,
          payment_method: method,
          ...(customer ? { customer_id: customer.id } : {}),
          items: entries.map((e) => ({ product_id: e.product.id, quantity: e.quantity })),
          notes: note.trim(),
          // Paid in full at the till. A credit sale leaves the whole amount to pay later.
          ...(method === 'credit' ? { due_date: dueText } : { amount_paid: koboText(total) }),
        },
      })
      id = inv.id
    })
    if (done) { toast('Sale saved'); replace({ name: 'invoice', id }) }
  }

  if (picker === 'item') return <ProductPicker onPick={add} onClose={() => setPicker(null)} />
  if (picker === 'customer') return <CustomerPicker onPick={(c) => { setCustomer(c); setPicker(null); if (!c && method === 'credit') setMethod('cash') }} onClose={() => setPicker(null)} />

  return (
    <Screen title="New sale" backButton noTabs>
      <div className="sec-h"><h2>Items</h2></div>
      {entries.length > 0 && (
        <div className="card">
          {entries.map((e) => (
            <div className="row" key={e.product.id}>
              <span className="mid">
                <span className="t" style={{ display: 'block' }}>{e.product.name}</span>
                <span className="d amt" style={{ display: 'block' }}>{money(e.product.selling_price)} each</span>
              </span>
              <span className="stepper">
                <button type="button" aria-label="Less" onClick={() => Number(e.quantity) > 1 ? setQty(e.product.id, String(Number(e.quantity) - 1)) : remove(e.product.id)}><Minus size={18} /></button>
                <input aria-label={`Quantity of ${e.product.name}`} inputMode="decimal" value={e.quantity} onChange={(ev) => setQty(e.product.id, ev.target.value)} />
                <button type="button" aria-label="More" onClick={() => setQty(e.product.id, String(Number(e.quantity) + 1))}><Plus size={18} /></button>
              </span>
            </div>
          ))}
        </div>
      )}
      <button className="btn outline" onClick={() => setPicker('item')}>{entries.length ? 'Add another item' : 'Add item'}</button>

      <div className="sec-h"><h2>Customer</h2></div>
      <button className="card row" onClick={() => setPicker('customer')}>
        <span className="mid"><span className="t" style={{ display: 'block' }}>{customer ? customer.name : 'Walk-in customer'}</span>
          <span className="d" style={{ display: 'block' }}>Tap to change</span></span>
      </button>

      <div className="sec-h"><h2>How did they pay?</h2></div>
      <Chips<Method> options={[['cash', 'Cash'], ['bank_transfer', 'Transfer'], ['pos', 'Card'], ['credit', 'Pay later']]} value={method} onChange={setMethod} />
      {method === 'credit' && !customer && <div className="note">Pick a customer to sell on credit.</div>}

      <div className="fld"><label>Note (optional)<input className="inp" style={{ display: 'block', marginTop: 6 }} value={note} onChange={(e) => setNote(e.target.value)} autoComplete="off" /></label></div>

      <div className="card">
        <KV label={method === 'credit' ? 'Total to pay later' : 'Total to collect'} value={money(koboText(total))} total />
      </div>
      <p className="cap">Includes VAT where the product charges it. The server checks the final amount when you save.</p>
      {saver.error && <div className="err" role="alert">{saver.error}</div>}
      <button className="btn primary" disabled={saver.busy || !entries.length} onClick={() => void save()}>
        {saver.busy && <span className="spin" />}Save sale
      </button>
    </Screen>
  )
}
