/** Record money received on a sale (money in only: cash, bank transfer or card). Never more than what is still owed. */
import { useState, type FormEvent } from 'react'
import type { PhoneInvoice, PhonePaymentReply } from '@/types/phone'
import { fromKobo, toKobo } from '@/lib/decimalMoney'
import { request } from '../session'
import { replace } from '../nav'
import { submit } from '../queue'
import { Busy, Chips, Failed, Field, Screen, toast, useLoad } from '../ui'
import { KV } from '../bits'
import { useSaver } from '../save'
import { money } from '../format'

export type PayMethod = 'cash' | 'bank_transfer' | 'pos'
export const PAYABLE = ['confirmed', 'partially_paid', 'credit', 'overdue']

/** null when the amount is fine, otherwise the words to show. Works in whole kobo, no floating point. */
export function paymentProblem(amount: string, due: string): string | null {
  const text = amount.trim()
  if (!/^\d{1,12}(\.\d{1,2})?$/.test(text)) return 'Type the amount in naira, for example 2500 or 2500.50.'
  const kobo = toKobo(text)
  if (kobo <= BigInt(0)) return 'The amount must be more than zero.'
  if (kobo > toKobo(due)) return `The amount is more than what is still owed, ${money(due)}.`
  return null
}

export default function RecordPayment({ id }: { id: string }) {
  const { data: inv, error, reload } = useLoad(`pay-${id}`, () => request<PhoneInvoice>(`/sales/invoices/${id}/`))
  return (
    <Screen title="Record payment" backButton noTabs>
      {error ? <Failed error={error} retry={reload} /> : !inv ? <Busy /> : <PayForm inv={inv} />}
    </Screen>
  )
}

function PayForm({ inv }: { inv: PhoneInvoice }) {
  const [amount, setAmount] = useState(fromKobo(toKobo(inv.amount_due)))
  const [method, setMethod] = useState<PayMethod>('cash')
  const [reference, setReference] = useState('')
  const saver = useSaver()
  const payable = PAYABLE.includes(inv.status) && toKobo(inv.amount_due) > BigInt(0)

  async function save(e: FormEvent) {
    e.preventDefault()
    const problem = paymentProblem(amount, inv.amount_due)
    if (problem) return saver.setError(problem)
    let after = ''
    let waiting = false
    const done = await saver.run('Record a payment', async (idempotencyKey) => {
      const result = await submit<PhonePaymentReply>({
        key: idempotencyKey,
        path: `/sales/invoices/${inv.id}/pay/`,
        body: { amount: amount.trim(), method, ...(reference.trim() ? { reference: reference.trim() } : {}) },
        title: `Payment on ${inv.invoice_number}`,
        detail: money(amount.trim()),
      })
      if (result.state === 'sent') after = result.data.invoice_amount_due
      else waiting = true
    })
    if (!done) return
    if (waiting) {
      toast('Saved on this phone. It will send when you are back online.')
      replace({ name: 'waiting' })
    } else {
      toast(`Payment saved. Still to pay ${money(after)}`)
      replace({ name: 'invoice', id: inv.id })
    }
  }

  if (!payable) {
    return <div className="note">This sale has nothing left to pay, or it cannot take a payment on the phone.</div>
  }
  return (
    <form className="stack" onSubmit={(e) => void save(e)}>
      <div className="card">
        <KV label="Sale" value={inv.invoice_number} />
        <KV label="Total" value={money(inv.total_amount)} />
        <KV label="Still to pay" value={money(inv.amount_due)} total />
      </div>
      <Field label="Amount received in naira" inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} autoComplete="off" />
      <div className="fld">
        <label>How was it paid?</label>
        <Chips<PayMethod> options={[['cash', 'Cash'], ['bank_transfer', 'Transfer'], ['pos', 'Card']]} value={method} onChange={setMethod} />
      </div>
      <Field label="Reference (optional)" value={reference} onChange={(e) => setReference(e.target.value)} maxLength={100} autoComplete="off" />
      <p className="cap">If your customer took off withholding tax, record that payment in the Audity desktop app. You cannot cancel a saved payment on the phone.</p>
      {saver.error && <div className="err" role="alert">{saver.error}</div>}
      <button className="btn primary" disabled={saver.busy}>{saver.busy && <span className="spin" />}Save payment</button>
    </form>
  )
}
