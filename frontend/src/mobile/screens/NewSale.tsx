/** New sale: pick items, maybe a customer, how it was paid, then save. */
import { useState } from 'react'
import { Minus } from '@phosphor-icons/react/dist/csr/Minus'
import { Plus } from '@phosphor-icons/react/dist/csr/Plus'
import { X } from '@phosphor-icons/react/dist/csr/X'
import type { Customer, Invoice, Warehouse } from '@/types'
import type { PhoneProduct } from '@/types/phone'
import { list } from '../session'
import { submit } from '../queue'
import { replace } from '../nav'
import { Chips, Screen, Search, toast, useDebounced, useLoad } from '../ui'
import { KV, PagedList, Row, usePaged } from '../bits'
import { useSaver } from '../save'
import { money, qty } from '../format'
import { bumpQuantity, koboText, quantityProblem, totalRangeKobo, scaled, totalKobo, type Line } from '../saleTotal'
import { FEATURES } from '../config'

type Method = 'cash' | 'bank_transfer' | 'pos' | 'credit'
const METHODS: [Method, string][] = [
  ['cash', 'Cash'], ['bank_transfer', 'Transfer'], ['pos', 'Card'],
  ...(FEATURES.creditSale ? [['credit', 'Pay later'] as [Method, string]] : []),
]

interface Entry { product: PhoneProduct; quantity: string }

/** The server does not send the product's tax type to the phone, so a taxed line can only be estimated. */
const taxUnknown = (e: Entry) => scaled(e.product.vat_rate ?? '0', 2) > BigInt(0) && e.product.tax_type === undefined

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
  const estimate = entries.some(taxUnknown)
  const range = totalRangeKobo(entries.map((e) => ({ ...toLine(e), taxUnknown: taxUnknown(e) })))
  const totalWords = range.low === range.high ? money(koboText(total)) : `${money(koboText(range.low))} to ${money(koboText(range.high))}`

  function add(p: PhoneProduct) {
    setEntries((list0) => list0.some((e) => e.product.id === p.id)
      ? list0.map((e) => e.product.id === p.id ? { ...e, quantity: bumpQuantity(e.quantity, 1) } : e)
      : [...list0, { product: p, quantity: '1' }])
    setPicker(null)
  }
  const setQty = (id: string, quantity: string) => setEntries((l) => l.map((e) => e.product.id === id ? { ...e, quantity } : e))
  const remove = (id: string) => setEntries((l) => l.filter((e) => e.product.id !== id))

  async function save() {
    if (!entries.length) return saver.setError('Add at least one item.')
    for (const e of entries) {
      const problem = quantityProblem(e.quantity)
      if (problem) return saver.setError(`${e.product.name}: ${problem}`)
    }
    if (!store) return saver.setError('No store found for this business. Ask your Audity contact for help.')
    if (method === 'credit' && !customer) return saver.setError('Pick a customer to sell on credit.')
    let id = ''
    let totalText = ''
    let waiting = false
    const done = await saver.run('Save a sale', async (idempotencyKey) => {
      const result = await submit<Invoice>({
        key: idempotencyKey,
        path: '/sales/invoices/',
        body: {
          warehouse_id: store.id,
          payment_method: method,
          ...(customer ? { customer_id: customer.id } : {}),
          items: entries.map((e) => ({ product_id: e.product.id, quantity: e.quantity.trim() })),
          notes: note.trim(),
          // No amount_paid: the server takes a phone sale as paid in full (or on credit), and works out
          // the due date of a credit sale itself, so the phone sends neither.
        },
        title: 'New sale',
        detail: `${customer ? customer.name.replace(/[\r\n]+/g, ' ').slice(0, 40) : 'Walk-in customer'}${estimate ? ', about ' : ', '}${totalWords}`,
      })
      if (result.state === 'sent') { id = result.data.id; totalText = result.data.total_amount } else waiting = true
    })
    if (!done) return
    if (waiting) {
      toast('Saved on this phone. It will send when you are back online.')
      replace({ name: 'waiting' })
    } else {
      toast(`Sale saved. Total ${money(totalText)}`)
      replace({ name: 'invoice', id })
    }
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
                <button type="button" aria-label="Less" onClick={() => scaled(e.quantity, 2) > BigInt(100) ? setQty(e.product.id, bumpQuantity(e.quantity, -1)) : remove(e.product.id)}><Minus size={18} /></button>
                <input aria-label={`Quantity of ${e.product.name}`} inputMode="decimal" value={e.quantity} onChange={(ev) => setQty(e.product.id, ev.target.value)} />
                <button type="button" aria-label="More" onClick={() => setQty(e.product.id, bumpQuantity(e.quantity, 1))}><Plus size={18} /></button>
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
      <Chips<Method> options={METHODS} value={method} onChange={setMethod} />
      {method === 'credit' && !customer && <div className="note">Pick a customer to sell on credit.</div>}

      <div className="fld"><label>Note (optional)<input className="inp" style={{ display: 'block', marginTop: 6 }} value={note} onChange={(e) => setNote(e.target.value)} maxLength={200} autoComplete="off" /></label></div>

      <div className="card">
        <KV label={method === 'credit' ? 'Total to pay later' : 'Total to collect'} value={totalWords} total />
      </div>
      {estimate && <div className="note" role="status">Total shown is an estimate, because VAT may or may not already be in the price. The final total comes from the server when you save.</div>}
      {!estimate && <p className="cap">The server checks the final amount when you save.</p>}
      <p className="cap">You cannot cancel a saved sale on the phone. Cancelling is done in the Audity desktop app.</p>
      {saver.error && <div className="err" role="alert">{saver.error}</div>}
      <button className="btn primary" disabled={saver.busy || !entries.length} onClick={() => void save()}>
        {saver.busy && <span className="spin" />}Save sale
      </button>
    </Screen>
  )
}
