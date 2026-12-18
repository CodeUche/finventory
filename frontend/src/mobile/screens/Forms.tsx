/** Add customer, add product and add expense. */
import { useState, type FormEvent } from 'react'
import type { Customer, ExpenseCategory, Warehouse } from '@/types'
import type { PhoneProduct } from '@/types/phone'
import { list, request } from '../session'
import { back } from '../nav'
import { Busy, Chips, Field, Screen, toast, useLoad } from '../ui'
import { isAmount, useSaver } from '../save'
import { todayIso } from '../format'

function SaveBar({ busy, error, label }: { busy: boolean; error: string; label: string }) {
  return (
    <>
      {error && <div className="err" role="alert">{error}</div>}
      <button className="btn primary" disabled={busy}>{busy && <span className="spin" />}{label}</button>
    </>
  )
}

export function AddCustomer() {
  const [name, setName] = useState('')
  const [phone, setPhone] = useState('')
  const [email, setEmail] = useState('')
  const [address, setAddress] = useState('')
  const [limit, setLimit] = useState('')
  const saver = useSaver()

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!name.trim()) return saver.setError('Type the customer name.')
    if (limit && !isAmount(limit)) return saver.setError('Credit limit must be a number, for example 50000.')
    const done = await saver.run('Add a customer', async (idempotencyKey) => {
      await request<Customer>('/customers/', {
        method: 'POST',
        idempotencyKey,
        body: { name: name.trim(), phone: phone.trim(), email: email.trim(), address: address.trim(), ...(limit ? { credit_limit: limit.trim() } : {}) },
      })
    })
    if (done) { toast('Customer added'); back() }
  }

  return (
    <Screen title="Add customer" backButton noTabs>
      <form className="stack" onSubmit={submit}>
        <Field label="Name" value={name} onChange={(e) => setName(e.target.value)} autoComplete="off" />
        <Field label="Phone" type="tel" value={phone} onChange={(e) => setPhone(e.target.value)} autoComplete="off" />
        <Field label="Email (optional)" type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoCapitalize="none" autoComplete="off" />
        <Field label="Address (optional)" value={address} onChange={(e) => setAddress(e.target.value)} autoComplete="off" />
        <Field label="Credit limit in naira (optional)" inputMode="decimal" value={limit} onChange={(e) => setLimit(e.target.value)} autoComplete="off" />
        <SaveBar busy={saver.busy} error={saver.error} label="Save customer" />
      </form>
    </Screen>
  )
}

const newCode = () => `P${Date.now().toString(36).toUpperCase().slice(-6)}${Math.floor(Math.random() * 36).toString(36).toUpperCase()}`

export function AddProduct() {
  const [name, setName] = useState('')
  const [price, setPrice] = useState('')
  const [cost, setCost] = useState('')
  const [onHand, setOnHand] = useState('')
  const [warn, setWarn] = useState('')
  const [code, setCode] = useState('')
  // Made once, so a retry sends the same body and the server can recognise it as the same save.
  const [autoCode] = useState(newCode)
  const saver = useSaver()

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!name.trim()) return saver.setError('Type the product name.')
    if (!isAmount(price)) return saver.setError('Type the selling price, for example 2500.')
    if (cost && !isAmount(cost)) return saver.setError('Cost price must be a number.')
    if (onHand && !isAmount(onHand)) return saver.setError('Stock on hand must be a number.')
    if (warn && !/^\d{1,6}$/.test(warn.trim())) return saver.setError('Warn me at must be a whole number.')
    const done = await saver.run('Add a product', async (idempotencyKey) => {
      const product = await request<PhoneProduct>('/inventory/products/', {
        method: 'POST',
        idempotencyKey,
        body: {
          name: name.trim(), sku: code.trim() || autoCode, selling_price: price.trim(), cost_price: (cost || '0').trim(),
          reorder_level: Number(warn || '0'), unit_of_measure: 'unit',
        },
      })
      if (onHand && Number(onHand) > 0) {
        const stores = await list<Warehouse>('/inventory/warehouses/')
        const store = stores.results.find((w) => w.is_default) ?? stores.results[0]
        if (!store) throw new Error('no store')
        try {
          await request(`/inventory/products/${product.id}/set-opening-balance/`, {
            method: 'POST',
            // Its own key, so a retry can never set the opening stock twice.
            idempotencyKey: `${idempotencyKey}-stock`,
            body: { warehouse_id: store.id, quantity: onHand.trim(), unit_cost: (cost || '0').trim() },
          })
        } catch {
          toast('Product saved, but the stock could not be set. Set it from the product screen later.')
        }
      }
    })
    if (done) { toast('Product added'); back() }
  }

  return (
    <Screen title="Add product" backButton noTabs>
      <form className="stack" onSubmit={submit}>
        <Field label="Name" value={name} onChange={(e) => setName(e.target.value)} autoComplete="off" />
        <Field label="Selling price in naira" inputMode="decimal" value={price} onChange={(e) => setPrice(e.target.value)} autoComplete="off" />
        <Field label="Cost price in naira (optional)" inputMode="decimal" value={cost} onChange={(e) => setCost(e.target.value)} autoComplete="off" />
        <Field label="Stock on hand now (optional)" inputMode="decimal" value={onHand} onChange={(e) => setOnHand(e.target.value)} autoComplete="off" />
        <Field label="Warn me when stock falls to (optional)" inputMode="numeric" value={warn} onChange={(e) => setWarn(e.target.value)} autoComplete="off" />
        <Field label="Product code (optional)" value={code} onChange={(e) => setCode(e.target.value)} autoCapitalize="characters" autoComplete="off" />
        <SaveBar busy={saver.busy} error={saver.error} label="Save product" />
      </form>
    </Screen>
  )
}

type Method = 'cash' | 'bank' | 'card'

export function AddExpense() {
  const cats = useLoad('expense-categories', () => list<ExpenseCategory>('/expenses/categories/'))
  const [amount, setAmount] = useState('')
  const [category, setCategory] = useState('')
  const [newCategory, setNewCategory] = useState('')
  const [note, setNote] = useState('')
  const [method, setMethod] = useState<Method>('cash')
  const saver = useSaver()
  const expenseCats = (cats.data?.results ?? []).filter((c) => !c.is_income)

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!isAmount(amount) || Number(amount) <= 0) return saver.setError('Type the amount, for example 3500.')
    const label = newCategory.trim()
    if (!category && !label) return saver.setError('Pick what the money was spent on, or type a new name.')
    const done = await saver.run('Add an expense', async (idempotencyKey) => {
      await request('/expenses/', {
        method: 'POST',
        idempotencyKey,
        body: {
          amount: amount.trim(), expense_date: todayIso(), payment_method: method, description: note.trim(),
          ...(label ? { category_label: label } : { category }),
        },
      })
    })
    if (done) { toast('Expense added'); back() }
  }

  return (
    <Screen title="Add expense" backButton noTabs>
      <form className="stack" onSubmit={submit}>
        <Field label="Amount in naira" inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} autoComplete="off" />
        <div className="fld">
          <label>What was it for?</label>
          {cats.loading ? <Busy /> : (
            <div className="chips wrap">
              {expenseCats.map((c) => (
                <button type="button" key={c.id} className="chip" aria-pressed={category === c.id && !newCategory}
                  onClick={() => { setCategory(c.id); setNewCategory('') }}>{c.name}</button>
              ))}
            </div>
          )}
        </div>
        <Field label={expenseCats.length ? 'Or type a new name' : 'Type a name, for example Transport'} value={newCategory}
          onChange={(e) => { setNewCategory(e.target.value); if (e.target.value) setCategory('') }} autoComplete="off" />
        <div className="fld">
          <label>Paid by</label>
          <Chips<Method> options={[['cash', 'Cash'], ['bank', 'Bank transfer'], ['card', 'Card']]} value={method} onChange={setMethod} />
        </div>
        <Field label="Note (optional)" value={note} onChange={(e) => setNote(e.target.value)} autoComplete="off" />
        <SaveBar busy={saver.busy} error={saver.error} label="Save expense" />
      </form>
    </Screen>
  )
}

