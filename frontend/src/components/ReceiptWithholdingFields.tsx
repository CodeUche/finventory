/**
 * "The customer withheld tax from this payment" - the extra fields on a receipt.
 *
 * Plain version of the rule: some customers (companies, government bodies) keep back a
 * percentage as tax and pay us the rest. The tax is worked out on the amount BEFORE VAT.
 * The invoice is still settled in full; the bank receives the smaller figure; the tax
 * waits as "WHT receivable" until the customer's credit note arrives.
 *
 * The rate list comes first from the business's dated rate schedule (the same one used for
 * suppliers). The older rate list and a typed rate stay available, and are all there is when
 * the schedule is empty or cannot be loaded.
 *
 * The page proposes the amount at the chosen rate (the server does the sum; amounts are
 * decimal strings, never added up here) and warns when the amount typed is different.
 * Needs an internet connection, so offline it says so instead of saving something half-done.
 */
import { useEffect, useRef, useState } from 'react'
import { cashApi, whtApi } from '@/services/api'
import { formatCurrency } from '@/lib/utils'
import { stripCommas } from '@/lib/utils'
import AmountInput from '@/components/AmountInput'
import type { WHTRate } from '@/types'

export interface WhtSpec {
  wht_payment_type?: string
  wht_payee_type?: 'company' | 'individual'
  wht_rate_id?: string
  wht_rate_percent?: string
  wht_amount: string
  wht_payer_tin?: string
  wht_certificate_reference?: string
}

interface Proposal {
  base_amount: string
  rate_percent: string
  proposed_amount: string
  cash_to_receive: string
  warning: string
}

const OTHER = '__other__'
const TYPE_PREFIX = 'type:'

interface ScheduleType { code: string; label: string; company_rate: string; individual_rate: string }

function useIsOnline() {
  const [online, setOnline] = useState(() => navigator.onLine)
  useEffect(() => {
    const on = () => setOnline(true)
    const off = () => setOnline(false)
    window.addEventListener('online', on)
    window.addEventListener('offline', off)
    return () => { window.removeEventListener('online', on); window.removeEventListener('offline', off) }
  }, [])
  return online
}

/** True when the server's refusal is about the credit note reference (a figure above the proposal). */
export const needsCreditNoteRef = (message: string) => /credit note/i.test(message)

export default function ReceiptWithholdingFields({
  invoiceId, amount, onChange, refusal = '',
}: {
  invoiceId: string
  /** The payment amount (the full amount settled against the invoice), digits and a decimal point. */
  amount: string
  onChange: (spec: WhtSpec | null) => void
  /** The server's own message when it refused the payment because of the tax withheld (shown here, not lost in a toast). */
  refusal?: string
}) {
  const online = useIsOnline()
  const [open, setOpen] = useState(false)
  const [rates, setRates] = useState<WHTRate[]>([])
  const [types, setTypes] = useState<ScheduleType[]>([])
  const [payee, setPayee] = useState<'company' | 'individual'>('company')
  const [rateChoice, setRateChoice] = useState('')
  const [otherPercent, setOtherPercent] = useState('')
  const [entered, setEntered] = useState('')
  const [enteredTouched, setEnteredTouched] = useState(false)
  const [tin, setTin] = useState('')
  const [cert, setCert] = useState('')
  const [proposal, setProposal] = useState<Proposal | null>(null)
  const [error, setError] = useState('')
  const seq = useRef(0)
  const certRef = useRef<HTMLInputElement>(null)
  const askCert = !!refusal && needsCreditNoteRef(refusal)
  // When the server wants the customer's credit note reference, take the person straight to that box.
  useEffect(() => { if (askCert && open) certRef.current?.focus() }, [askCert, refusal, open])

  useEffect(() => {
    if (!open || rates.length) return
    whtApi.rates().then((res) => {
      const list: WHTRate[] = res.data.results ?? res.data
      setRates(list.filter((r) => r.is_active !== false))
    }).catch(() => { /* the typed-percentage choice still works */ })
  }, [open, rates.length])

  useEffect(() => {
    if (!open || !online) return
    let cancelled = false
    Promise.resolve().then(() => cashApi.whtPaymentTypes())
      .then((res) => { if (!cancelled) setTypes(res?.data?.results ?? []) })
      .catch(() => { if (!cancelled) setTypes([]) /* the older list and a typed rate still work */ })
    return () => { cancelled = true }
  }, [open, online])

  const percent = rateChoice === OTHER ? otherPercent : ''
  const paymentType = rateChoice.startsWith(TYPE_PREFIX) ? rateChoice.slice(TYPE_PREFIX.length) : ''
  const rateId = rateChoice && rateChoice !== OTHER && !paymentType ? rateChoice : ''
  const chosenType = types.find((t) => t.code === paymentType)
  // "Company or individual" only matters when the schedule has two different rates for this kind.
  const payeeMatters = !!chosenType && Number(chosenType.company_rate) !== Number(chosenType.individual_rate)
  const payeeUsed: 'company' | 'individual' = payeeMatters ? payee : 'company'
  const amountClean = stripCommas(amount)

  // Ask the server what the tax should be whenever the amount or the rate changes.
  useEffect(() => {
    if (!open || !online) return
    const haveRate = (rateId || percent || paymentType) && Number(amountClean) > 0
    if (!haveRate) { setProposal(null); return }
    const mine = ++seq.current
    const t = setTimeout(async () => {
      try {
        const res = await cashApi.whtProposal({
          invoice: invoiceId, amount: amountClean,
          ...(paymentType ? { payment_type: paymentType, payee_type: payeeUsed }
            : rateId ? { wht_rate_id: rateId } : { rate_percent: percent }),
          ...(enteredTouched && entered ? { entered_amount: stripCommas(entered) } : {}),
        })
        if (mine !== seq.current) return
        setProposal(res.data)
        setError('')
        if (!enteredTouched) setEntered(res.data.proposed_amount)
      } catch (e: any) {
        if (mine !== seq.current) return
        setProposal(null)
        setError(e?.response?.data?.error ?? 'Could not work out the tax. Check the rate.')
      }
    }, 350)
    return () => clearTimeout(t)
  }, [open, online, invoiceId, amountClean, rateId, percent, paymentType, payeeUsed, enteredTouched, entered])

  // Tell the page what to send. Nothing is sent unless the box is ticked and the tax is filled in.
  useEffect(() => {
    if (!open || !entered || !(rateId || percent || paymentType)) { onChange(null); return }
    onChange({
      ...(paymentType ? { wht_payment_type: paymentType, wht_payee_type: payeeUsed }
        : rateId ? { wht_rate_id: rateId } : { wht_rate_percent: percent }),
      wht_amount: stripCommas(entered),
      ...(tin ? { wht_payer_tin: tin } : {}),
      ...(cert ? { wht_certificate_reference: cert } : {}),
    })
     
  }, [open, entered, rateId, percent, paymentType, payeeUsed, tin, cert])

  if (!online) {
    return (
      <p className="text-xs mt-2" style={{ color: 'var(--ds-muted)' }} role="note">
        Recording tax withheld by the customer needs an internet connection. Connect first, or record the
        payment in full and ask your accountant to adjust it.
      </p>
    )
  }

  return (
    <div className="mt-2 rounded-lg p-3 space-y-2" style={{ background: 'var(--ds-card)', border: '1px solid var(--ds-card-bd)' }}>
      <label className="flex items-center gap-2 text-sm cursor-pointer" style={{ color: 'var(--ds-title)' }}>
        <input
          type="checkbox" checked={open}
          onChange={(e) => { setOpen(e.target.checked); if (!e.target.checked) { onChange(null); setProposal(null) } }}
        />
        The customer withheld tax from this payment
      </label>

      {open && (
        <div className="space-y-2">
          <div className="flex gap-2">
            <select className="input flex-1 text-sm" value={rateChoice} aria-label="Tax rate"
              onChange={(e) => { setRateChoice(e.target.value); setEnteredTouched(false); setEntered('') }}>
              <option value="">Choose the tax rate</option>
              {types.length > 0 && (
                <optgroup label="Your rate schedule (kind of payment)">
                  {types.map((t) => (
                    <option key={t.code} value={TYPE_PREFIX + t.code}>
                      {t.label} ({Number(t.company_rate) === Number(t.individual_rate)
                        ? `${Number(t.company_rate)}%`
                        : `company ${Number(t.company_rate)}%, individual ${Number(t.individual_rate)}%`})
                    </option>
                  ))}
                </optgroup>
              )}
              {rates.length > 0 && (
                <optgroup label={types.length > 0 ? 'Older rate list' : 'Rate list'}>
                  {rates.map((r) => (
                    <option key={r.id} value={r.id}>{r.transaction_type} ({Number(r.company_rate)}%)</option>
                  ))}
                </optgroup>
              )}
              <option value={OTHER}>Another rate (type it)</option>
            </select>
            {rateChoice === OTHER && (
              <input className="input w-24 text-sm" inputMode="decimal" placeholder="%" aria-label="Rate in percent"
                value={otherPercent}
                onChange={(e) => { setOtherPercent(e.target.value.replace(/[^0-9.]/g, '')); setEnteredTouched(false); setEntered('') }} />
            )}
          </div>

          {payeeMatters && (
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Your business is paid as</label>
              <select className="input w-full text-sm" value={payee} aria-label="Paid to us as"
                onChange={(e) => { setPayee(e.target.value as 'company' | 'individual'); setEnteredTouched(false); setEntered('') }}>
                <option value="company">A company</option>
                <option value="individual">An individual (sole trader)</option>
              </select>
            </div>
          )}

          <div>
            <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Tax the customer withheld (NGN)</label>
            <AmountInput className="input w-full text-sm" value={entered} placeholder="0.00"
              onChange={(v) => { setEntered(v); setEnteredTouched(true) }} />
          </div>

          {entered && !(rateId || percent || paymentType) && (
            <p className="text-xs" role="note" data-testid="wht-needs-rate" style={{ color: 'var(--ds-warn)' }}>
              Choose the tax rate (or the kind of payment). Until you do, no tax withheld is recorded with this payment.
            </p>
          )}
          {proposal && (
            <p className="text-xs" style={{ color: 'var(--ds-muted)' }}>
              Tax is worked out on {formatCurrency(proposal.base_amount)} (the amount before VAT).
              At {Number(proposal.rate_percent)}% that is {formatCurrency(proposal.proposed_amount)}.
              The invoice is settled at {formatCurrency(amountClean)}; you receive{' '}
              {formatCurrency(String(Math.max(0, Number(amountClean) - Number(stripCommas(entered) || 0)).toFixed(2)))} in the bank.
            </p>
          )}
          {proposal?.warning && (
            <p className="text-xs rounded px-2 py-1.5" role="alert"
              style={{ color: 'var(--ds-warn)', background: 'color-mix(in srgb, var(--ds-warn) 12%, transparent)' }}>
              {proposal.warning}
            </p>
          )}
          {error && <p className="text-xs" style={{ color: 'var(--ds-bad)' }} role="alert">{error}</p>}

          {refusal && (
            <p className="text-xs rounded px-2 py-1.5" role="alert" data-testid="wht-refusal"
              style={{ color: 'var(--ds-bad)', background: 'color-mix(in srgb, var(--ds-bad) 12%, transparent)' }}>
              {refusal}
            </p>
          )}
          <div className="grid grid-cols-2 gap-2">
            <input className="input text-sm" placeholder="Customer's TIN (optional)" value={tin}
              onChange={(e) => setTin(e.target.value)} aria-label="Customer's TIN" />
            <input ref={certRef} className="input text-sm" aria-invalid={askCert || undefined}
              placeholder={askCert ? "Customer's credit note reference (needed)" : 'Credit note number (if you have it)'} value={cert}
              onChange={(e) => setCert(e.target.value)} aria-label="Credit note number" />
          </div>
          <p className="text-xs" style={{ color: 'var(--ds-muted)' }}>
            Until the customer sends their tax credit note, this stays on your "Tax withheld by customers" list.
          </p>
        </div>
      )}
    </div>
  )
}
