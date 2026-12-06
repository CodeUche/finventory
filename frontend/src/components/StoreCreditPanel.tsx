import { useCallback, useEffect, useRef, useState } from 'react'
import toast from 'react-hot-toast'
import { Wallet, Plus, Printer, X, Loader2, Banknote } from 'lucide-react'
import { customerApi } from '@/services/api'
import { formatCurrency, formatDate, stripCommas, apiErrorMessage } from '@/lib/utils'
import AmountInput from '@/components/AmountInput'
import DateInput from '@/components/DateInput'
import { useEscapeLayer } from '@/lib/escapeStack'
import { newIdempotencyKey } from '@/lib/idempotency'
import { useIsOnline, OFFLINE_MONEY_MESSAGE } from '@/hooks/useIsOnline'
import RefundReasonDialog from '@/components/refunds/RefundReasonDialog'
import { methodWords } from '@/lib/refundReasons'
import { printStoreCreditReceipt, type StoreCreditReceipt } from '@/lib/storeCreditReceipt'

interface Movement {
  id: string
  kind: string
  kind_label: string
  amount: string
  balance_after: string
  date: string
  receipt_number: string
  invoice_number: string
  source_ref: string
  recorded_by: string
}

interface Props {
  customerId: string
  customerName: string
  /** staff with write access to Customers (the server checks again) */
  canTopUp: boolean
  /** manager, admin or owner */
  canDecide: boolean
  onChanged?: () => void
}

// The server's own words (error or detail) win over our generic text.
const apiError = (e: unknown, fallback: string) => apiErrorMessage(e, fallback)
const todayStr = () => new Date().toISOString().split('T')[0]

/** Top-up validation in plain words (the server checks the same things). Returns null when fine. */
export function topUpError(amount: string, method: string, reference: string, date: string): string | null {
  const n = parseFloat(stripCommas(amount))
  if (!n || n <= 0) return 'Enter an amount more than zero.'
  if (!['cash', 'bank_transfer', 'card'].includes(method)) return 'Choose how the customer paid.'
  if (method !== 'cash' && !reference.trim()) return 'Enter the bank or card reference for this payment.'
  if (date > todayStr()) return 'The date cannot be in the future.'
  return null
}

/** Store credit on the customer page: balance, "Add store credit", history, receipt, and pay-out of unused credit. */
export default function StoreCreditPanel({ customerId, customerName, canTopUp, canDecide, onChanged }: Props) {
  const online = useIsOnline()
  const [balance, setBalance] = useState<string | null>(null)
  const [movements, setMovements] = useState<Movement[]>([])
  const [showHistory, setShowHistory] = useState(false)
  const [showTopUp, setShowTopUp] = useState(false)
  const [showCashOut, setShowCashOut] = useState(false)
  const [receipt, setReceipt] = useState<StoreCreditReceipt | null>(null)
  const [busy, setBusy] = useState(false)
  const [amount, setAmount] = useState('')
  const [method, setMethod] = useState('cash')
  const [reference, setReference] = useState('')
  const [note, setNote] = useState('')
  const [date, setDate] = useState(todayStr())
  const [touched, setTouched] = useState(false)
  const [outAmount, setOutAmount] = useState('')
  const [outMethod, setOutMethod] = useState('cash')
  const key = useRef(newIdempotencyKey())

  const load = useCallback(async () => {
    try {
      const { data } = await customerApi.storeCredit(customerId)
      setBalance(data.balance)
      setMovements(data.movements ?? [])
    } catch { /* offline or no access: keep what we had */ }
  }, [customerId])
  useEffect(() => { setBalance(null); setMovements([]); setShowHistory(false); load() }, [load])

  useEscapeLayer(showTopUp && !busy, () => setShowTopUp(false))
  useEscapeLayer(!!receipt, () => setReceipt(null))

  const openTopUp = () => {
    setAmount(''); setMethod('cash'); setReference(''); setNote(''); setDate(todayStr()); setTouched(false)
    key.current = newIdempotencyKey(); setShowTopUp(true)
  }
  const problem = topUpError(amount, method, reference, date)

  const saveTopUp = async () => {
    setTouched(true)
    if (problem || busy || !online) return
    setBusy(true)
    try {
      const { data } = await customerApi.topUp(customerId, {
        amount: stripCommas(amount), method, reference: reference.trim(), note: note.trim(), date,
      }, key.current)
      setShowTopUp(false)
      setReceipt(data.receipt)
      toast.success(`Store credit ${data.receipt.receipt_number} saved`)
      await load(); onChanged?.()
    } catch (e) { toast.error(apiError(e, 'Could not add this store credit')) }
    finally { setBusy(false) }
  }

  const bal = parseFloat(balance ?? '0')
  const outError = () => {
    const n = parseFloat(stripCommas(outAmount))
    if (!n || n <= 0) return 'Enter how much to pay out.'
    if (n > bal) return `The customer only has ${formatCurrency(balance ?? '0')}.`
    return null
  }

  return (
    <div className="space-y-3" data-testid="store-credit-panel">
      <div className="bg-surface-800 rounded-xl p-4 flex items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div className="w-9 h-9 rounded-lg bg-emerald-500/15 flex items-center justify-center"><Wallet size={16} className="text-emerald-400" /></div>
          <div>
            <p className="text-xs text-slate-500">Store credit</p>
            <p className="text-lg font-bold text-emerald-400" data-testid="store-credit-balance">{formatCurrency(balance ?? '0')}</p>
          </div>
        </div>
        {canTopUp && (
          <button className="btn-primary" onClick={openTopUp} disabled={!online} title={online ? undefined : OFFLINE_MONEY_MESSAGE}>
            <Plus size={14} /> Add store credit
          </button>
        )}
      </div>
      {!online && canTopUp && <p className="text-xs text-amber-400">{OFFLINE_MONEY_MESSAGE}</p>}

      <div className="flex flex-wrap gap-2">
        <button className="btn-secondary" onClick={() => setShowHistory((v) => !v)}>
          {showHistory ? 'Hide store credit history' : 'Store credit history'}
        </button>
        {canTopUp && bal > 0 && (
          <button className="btn-ghost" disabled={!online} title={online ? undefined : OFFLINE_MONEY_MESSAGE}
            onClick={() => { setOutAmount(''); setOutMethod('cash'); key.current = newIdempotencyKey(); setShowCashOut(true) }}>
            <Banknote size={14} /> Pay out unused credit
          </button>
        )}
      </div>

      {showHistory && (
        <div className="rounded-xl border border-surface-700 overflow-hidden" data-testid="store-credit-history">
          {movements.length === 0 ? (
            <p className="p-4 text-sm text-slate-400">No store credit yet.</p>
          ) : (
            <table className="w-full text-xs">
              <thead className="bg-surface-800 text-slate-400">
                <tr><th className="text-left p-2">Date</th><th className="text-left p-2">What</th><th className="text-right p-2">Amount</th><th className="text-right p-2">Balance</th></tr>
              </thead>
              <tbody>
                {movements.map((m) => (
                  <tr key={m.id} className="border-t border-surface-700">
                    <td className="p-2 text-slate-300">{formatDate(m.date)}</td>
                    <td className="p-2 text-white">
                      {m.kind_label}
                      <span className="block text-[10px] text-slate-500">
                        {[m.receipt_number, m.invoice_number, m.recorded_by].filter(Boolean).join(' · ')}
                      </span>
                    </td>
                    <td className={`p-2 text-right font-medium ${parseFloat(m.amount) < 0 ? 'text-red-400' : 'text-emerald-400'}`}>{formatCurrency(m.amount)}</td>
                    <td className="p-2 text-right text-slate-300">{formatCurrency(m.balance_after)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}

      {showTopUp && (
        <div className="fixed inset-0 z-[95] flex items-center justify-center p-4" role="dialog" aria-modal="true" aria-label="Add store credit">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => !busy && setShowTopUp(false)} />
          <div className="relative ds-dialog" data-kit-skip="">
            <button type="button" onClick={() => setShowTopUp(false)} className="ds-dialog-x" aria-label="Close"><X size={20} /></button>
            <h2 className="ds-dialog-title">Add store credit</h2>
            <p className="ds-dialog-text">{customerName} pays now and can spend it later. No VAT is charged on this; VAT is added when the credit is used.</p>
            <div className="text-left mt-4 space-y-3">
              <div><label className="label">Amount</label><AmountInput className="input" value={amount} onChange={setAmount} placeholder="0.00" /></div>
              <div>
                <label className="label" htmlFor="sc-method">Paid by</label>
                <select id="sc-method" className="input" value={method} onChange={(e) => setMethod(e.target.value)}>
                  <option value="cash">Cash</option>
                  <option value="bank_transfer">Bank transfer</option>
                  <option value="card">Card / POS</option>
                </select>
              </div>
              <div>
                <label className="label" htmlFor="sc-ref">Reference {method === 'cash' ? '(optional)' : '(required)'}</label>
                <input id="sc-ref" className="input" value={reference} maxLength={100} onChange={(e) => setReference(e.target.value)} />
              </div>
              <div><label className="label">Date</label><DateInput value={date} onChange={setDate} /></div>
              <div><label className="label" htmlFor="sc-note">Note (optional)</label><input id="sc-note" className="input" value={note} onChange={(e) => setNote(e.target.value)} /></div>
              {touched && problem && <p role="alert" className="text-sm text-red-400">{problem}</p>}
              {!online && <p role="alert" className="text-sm text-amber-400">{OFFLINE_MONEY_MESSAGE}</p>}
            </div>
            <div className="ds-dialog-actions">
              <button type="button" className="btn-secondary" onClick={() => setShowTopUp(false)} disabled={busy}>Cancel</button>
              <button type="button" className="btn-primary justify-center" onClick={saveTopUp} disabled={busy || !online}>
                {busy ? <Loader2 size={16} className="animate-spin" /> : 'Save and print receipt'}
              </button>
            </div>
          </div>
        </div>
      )}

      {receipt && (
        <div className="fixed inset-0 z-[95] flex items-center justify-center p-4" role="dialog" aria-modal="true" aria-label="Store credit receipt">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => setReceipt(null)} />
          <div className="relative ds-dialog" data-kit-skip="">
            <button type="button" onClick={() => setReceipt(null)} className="ds-dialog-x" aria-label="Close"><X size={20} /></button>
            <h2 className="ds-dialog-title">Store credit receipt {receipt.receipt_number}</h2>
            <p className="ds-dialog-text">
              {receipt.customer_name} added {formatCurrency(receipt.amount)} ({methodWords(receipt.method)}).{'\n'}
              New balance: {formatCurrency(receipt.balance_after)}
            </p>
            <div className="ds-dialog-actions">
              <button type="button" className="btn-secondary" onClick={() => printStoreCreditReceipt(receipt, 'a4')}><Printer size={14} /> Print A4</button>
              <button type="button" className="btn-secondary" onClick={() => printStoreCreditReceipt(receipt, '80mm')}><Printer size={14} /> Print 80mm</button>
              <button type="button" className="btn-primary" onClick={() => setReceipt(null)}>Done</button>
            </div>
          </div>
        </div>
      )}

      {showCashOut && (
        <RefundReasonDialog
          title="Pay out unused store credit"
          summary={[`${customerName} has ${formatCurrency(balance ?? '0')}. A manager has to approve this; the owner can approve their own.`]}
          moneyTaken confirmText={canDecide ? 'Pay out' : 'Ask for approval'} busy={busy} offline={!online}
          extraError={outError}
          extra={(
            <>
              <div><label className="label">Amount</label><AmountInput className="input" value={outAmount} onChange={setOutAmount} placeholder="0.00" /></div>
              <div>
                <label className="label">Pay it back by</label>
                <select className="input" value={outMethod} onChange={(e) => setOutMethod(e.target.value)}>
                  <option value="cash">Cash</option>
                  <option value="bank_transfer">Bank transfer</option>
                </select>
              </div>
            </>
          )}
          onClose={() => setShowCashOut(false)}
          onSubmit={async (reason) => {
            setBusy(true)
            try {
              const { data } = await customerApi.cashOutCredit(customerId, { amount: stripCommas(outAmount), method: outMethod, ...reason }, key.current)
              toast.success(data?.outcome === 'requested' ? 'Sent to your manager for approval.' : 'Store credit paid out')
              setShowCashOut(false); await load(); onChanged?.()
            } catch (e) { toast.error(apiError(e, 'Could not pay out this credit')) }
            finally { setBusy(false) }
          }}
        />
      )}
    </div>
  )
}
