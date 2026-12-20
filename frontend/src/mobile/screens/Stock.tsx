/** Product list with stock on hand, and one product. */
import { useState } from 'react'
import { Plus } from '@phosphor-icons/react/dist/csr/Plus'
import type { StockItem } from '@/types'
import type { PhoneProduct } from '@/types/phone'
import { list, request, useLevel } from '../session'
import { FEATURES } from '../config'
import { go } from '../nav'
import { Busy, Failed, Screen, Search, useDebounced, useLoad } from '../ui'
import { KV, PagedList, Row, usePaged } from '../bits'
import { money, qty } from '../format'

function StockPill({ product }: { product: PhoneProduct }) {
  if (product.total_stock === undefined || product.product_type === 'service') return null
  const tone = product.total_stock <= 0 ? 'r' : product.total_stock <= product.reorder_level ? 'y' : 'g'
  return <span className={`pill ${tone}`}>{qty(product.total_stock)} in stock</span>
}

export function StockList() {
  const [search, setSearch] = useState('')
  const full = useLevel() === 'full'
  const paged = usePaged<PhoneProduct>('/inventory/products/', { slim: '1', search: useDebounced(search) })
  return (
    <Screen title="Stock">
      <Search value={search} onChange={setSearch} placeholder="Search name, code or barcode" />
      <PagedList paged={paged} empty="No products found." row={(p) => (
        <Row key={p.id} avatar={p.name} title={p.name} detail={p.sku}
          end={<><span className="amt">{money(p.selling_price)}</span><StockPill product={p} /></>}
          onClick={() => go({ name: 'product', id: p.id })} />
      )} />
      {FEATURES.addRecords && full && <button className="fab" onClick={() => go({ name: 'add-product' })}><Plus size={22} />Add product</button>}
    </Screen>
  )
}

export function ProductView({ id }: { id: string }) {
  const { data: p, error, reload } = useLoad(`product-${id}`, () => request<PhoneProduct>(`/inventory/products/${id}/`))
  const stock = useLoad(`product-stock-${id}`, () => list<StockItem>('/inventory/stock/', { product: id }))
  return (
    <Screen title="Product" backButton noTabs>
      {error ? <Failed error={error} retry={reload} /> : !p ? <Busy /> : (
        <>
          <section className="card hero">
            <div className="cap">{p.sku}{p.category_name ? ` \u00b7 ${p.category_name}` : ''}</div>
            <h2 style={{ margin: '4px 0' }}>{p.name}</h2>
            <div className="v amt">{money(p.selling_price)}</div>
            <StockPill product={p} />
          </section>
          <div className="card">
            {p.cost_price != null && <KV label="Cost price" value={money(p.cost_price)} />}
            <KV label="Unit" value={p.unit_of_measure || 'unit'} />
            <KV label="Warn when stock reaches" value={p.reorder_level} />
            {p.barcode && <KV label="Barcode" value={p.barcode} />}
          </div>
          <div className="sec-h"><h2>Stock by store</h2></div>
          {stock.error ? <Failed error={stock.error} retry={stock.reload} /> : !stock.data ? <Busy /> : stock.data.results.length === 0 ? (
            <div className="empty">No stock recorded.</div>
          ) : (
            <div className="card">
              {stock.data.results.map((s) => <KV key={s.id} label={s.warehouse_name} value={qty(s.quantity_on_hand)} />)}
            </div>
          )}
        </>
      )}
    </Screen>
  )
}
