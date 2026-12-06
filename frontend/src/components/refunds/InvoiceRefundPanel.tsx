import { useEffect, useRef, useState } from 'react'
import toast from 'react-hot-toast'
import { Clock, Banknote } from 'lucide-react'
import { salesApi } from '@/services/api'
import { confirmDialog, promptDialog } from '@/lib/dialog'
import { formatCurrency, formatDate, stripCommas, apiErrorMessage } from '@/lib/utils'
import AmountInput from '@/components/AmountInput'
import { newIdempotencyKey } from '@/lib/idempotency'
import { useIsOnline, OFFLINE_MONEY_MESSAGE } from '@/hooks/useIsOnline'
import { methodWords, payoutText, refundDoneText, type PendingRefundRequest, type RefundPayout } from '@/lib/refundReasons'
import RefundReasonDialog from './RefundReasonDialog'
import RefundDoneDialog from './RefundDoneDialog'

interface Props {
  invoice: {
    id: string
    status: string
    pending_refund_request?: PendingRefundRequest | null
    refund_payouts?: RefundPayout[]
  }
  /** manager, admin or owner */
  canDecide: boolean
  isOwner: boolean
  userId?: string
  /** edit-level Sales access */
  canEdit: boolean
  onChanged: () => void
}

// The server's own words (error or detail) win over our generic text.
const apiError = (e: unknown, fallback: string) => apiErrorMessage(e, fallback)

/** Pending approval, refund states ("Refund pending at provider"), and the partial deposit refund. */
export default function InvoiceRefundPanel({ invoice, canDecide, isOwner, userId, canEdit, onChanged }: Props) {
  const online = useIsOnline()
  const req = invoice.pending_refund_request ?? null
  const payouts = invoice.refund_payouts ?? []
  const [busy, setBusy] = useState(false)
  const [doneFor, setDoneFor] = useState<RefundPayout | null>(null)
  const [showRefund, setShowRefund] = useState(false)
  const [info, setInfo] = useState<{ cap: string; held_by_method: Record<string, string> } | null>(null)
  const [amount, setAmount] = useState('')
  const [method, setMethod] = useState('')
  const key = useRef(newIdempotencyKey())

  const eligible = canEdit && !req && !['voided', 'draft', 'returned'].includes(invoice.status)
  useEffect(() => {
    if (!eligible || !online) { setInfo(null); return }
    let alive = true
    salesApi.refundInfo(invoice.id).then(({ data }) => { if (alive) setInfo(data) }).catch(() => { if (alive) setInfo(null) })
    return () => { alive = false }
  }, [invoice.id, invoice.status, eligible, online, payouts.length])

  const run = async (work: () => Promise<unknown>, ok: string | (() => Promise<string>), fallback: string) => {
    setBusy(true)
    try { await work(); toast.success(typeof ok === 'function' ? await ok() : ok); onChanged() }
    catch (e) { toast.error(apiError(e, fallback)) }
    finally { setBusy(false) }
  }

  const approve = async () => {
    if (!req) return
    const question = req.kind === 'void'
      ? `Approve this void? ${formatCurrency(req.amount)} will be owed back to the customer.`
      : `Approve giving back ${formatCurrency(req.amount)}?`
    if (!(await confirmDialog(question, { confirmText: 'Approve', danger: false }))) return
    await run(
      () => salesApi.approveRefund(req.id, key.current),
      // An approved gateway refund is only recorded until a person confirms the provider paid it back.
      async () => {
        try {
          const { data } = await salesApi.invoice(invoice.id)
          return refundDoneText(data?.refund_payouts, 'Approved and carried out')
        } catch { return 'Approved and carried out' }
      },
      'Could not approve this request',
    )
  }
  const reject = async () => {
    if (!req) return
    const note = await promptDialog('Why are you rejecting this?', { optional: false, multiline: true, confirmText: 'Reject' })
    if (note === null) return
    await run(() => salesApi.rejectRefund(req.id, note), 'Request rejected', 'Could not reject this request')
  }
  const withdraw = async () => {
    if (!req) return
    if (!(await confirmDialog('Withdraw your request?', { confirmText: 'Withdraw', danger: false }))) return
    await run(() => salesApi.rejectRefund(req.id, 'Withdrawn by the person who asked'), 'Request withdrawn', 'Could not withdraw the request')
  }
  const markFailed = async (p: RefundPayout) => {
    const note = await promptDialog('What went wrong with this refund?', { optional: false, multiline: true, confirmText: 'Save' })
    if (note === null) return
    await run(() => salesApi.markRefundFailed(p.id, note), 'Marked as failed. The money is still owed to the customer.', 'Could not save this')
  }

  const requestLine = req
    ? `Asked by ${req.requested_by_name ?? 'someone'} on ${formatDate(req.requested_at)}. Reason: ${req.reason_label}` +
      `${req.reason_note ? ` (${req.reason_note})` : ''}. It expires on ${formatDate(req.expires_at)}.`
    : ''
  const ownRequest = !!req && req.requested_by === userId
  const mayDecide = canDecide && !!req && (!ownRequest || isOwner)

  const refundAmountError = () => {
    const n = parseFloat(stripCommas(amount))
    if (!n || n <= 0) return 'Enter how much to give back.'
    if (info && n > parseFloat(info.cap)) return `At most ${formatCurrency(info.cap)} can be given back here.`
    if (!method) return 'Choose how to pay it back.'
    return null
  }
  const heldMethods = Object.keys(info?.held_by_method ?? {})

  if (!req && payouts.length === 0 && !(eligible && info && parseFloat(info.cap) > 0)) return null

  return (
    <div className="space-y-3" data-testid="refund-panel">
      {req && (
        <div role="status" className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 space-y-2">
          <p className="flex items-center gap-2 text-sm font-semibold text-amber-300">
            <Clock size={15} />
            {req.kind === 'void' ? 'Void waiting for approval' : `Refund of ${formatCurrency(req.amount)} waiting for approval`}
          </p>
          <p className="text-xs text-slate-300">{requestLine}</p>
          <p className="text-xs text-slate-400">Until it is decided, this invoice cannot be edited, paid, delivered or returned.</p>
          {!online && <p className="text-xs text-amber-400">{OFFLINE_MONEY_MESSAGE}</p>}
          <div className="flex flex-wrap gap-2">
            {mayDecide && (
              <>
                <button className="btn-primary" disabled={busy || !online} onClick={approve}>{req.kind === 'void' ? 'Approve void' : 'Approve'}</button>
                <button className="btn-secondary" disabled={busy || !online} onClick={reject}>Reject</button>
              </>
            )}
            {ownRequest && <button className="btn-ghost" disabled={busy || !online} onClick={withdraw}>Withdraw my request</button>}
            {canDecide && ownRequest && !isOwner && (
              <span className="text-xs text-slate-400 self-center">You asked for this, so someone else has to approve it.</span>
            )}
          </div>
        </div>
      )}

      {payouts.length > 0 && (
        <div className="rounded-xl border border-surface-700 bg-surface-800 p-4 space-y-2">
          <p className="text-xs uppercase tracking-wider text-slate-500">Money going back to the customer</p>
          {payouts.map((p) => (
            <div key={p.id} className="flex flex-wrap items-center justify-between gap-2 text-sm">
              <div>
                <p className="text-white font-medium">{formatCurrency(p.amount)} by {methodWords(p.method)}</p>
                <p className={`text-xs ${p.status === 'failed' ? 'text-red-400' : p.status === 'pending' ? 'text-amber-300' : 'text-emerald-400'}`}>
                  {payoutText(p)}{p.provider_reference ? ` · ref ${p.provider_reference}` : ''}{p.done_on ? ` · ${formatDate(p.done_on)}` : ''}
                </p>
              </div>
              {canDecide && (p.status === 'pending' || p.status === 'failed') && (
                <div className="flex gap-2">
                  <button className="btn-secondary" disabled={busy || !online} onClick={() => setDoneFor(p)}>Mark refund done</button>
                  {p.status === 'pending' && (
                    <button className="btn-ghost" disabled={busy || !online} onClick={() => markFailed(p)}>Refund failed</button>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      {eligible && info && parseFloat(info.cap) > 0 && (
        <button
          className="w-full flex items-center justify-center gap-2 py-2.5 rounded-xl border border-sky-500/30 text-sky-400 hover:bg-sky-500/10 text-sm font-medium transition-colors"
          disabled={!online} title={online ? undefined : OFFLINE_MONEY_MESSAGE}
          onClick={() => {
            setAmount(''); setMethod(heldMethods.length === 1 ? heldMethods[0] : '')
            key.current = newIdempotencyKey(); setShowRefund(true)
          }}
        >
          <Banknote size={14} /> Refund part of the money
        </button>
      )}

      {showRefund && info && (
        <RefundReasonDialog
          title="Refund part of the money"
          summary={[`You can give back up to ${formatCurrency(info.cap)}. A manager has to approve it. The invoice stays open.`]}
          moneyTaken confirmText="Ask for approval" busy={busy} offline={!online}
          extraError={refundAmountError}
          extra={(
            <>
              <div><label className="label">Amount</label><AmountInput className="input" value={amount} onChange={setAmount} placeholder="0.00" /></div>
              <div>
                <label className="label">Pay it back by</label>
                <select className="input" value={method} onChange={(e) => setMethod(e.target.value)}>
                  <option value="">Choose</option>
                  {heldMethods.map((m) => <option key={m} value={m}>{methodWords(m)} (paid {formatCurrency(info.held_by_method[m])})</option>)}
                </select>
              </div>
            </>
          )}
          onClose={() => setShowRefund(false)}
          onSubmit={async (reason) => {
            setBusy(true)
            try {
              const { data } = await salesApi.refundDeposit(invoice.id, { amount: stripCommas(amount), method, ...reason }, key.current)
              toast.success(data?.outcome === 'requested' ? 'Sent to your manager for approval.' : refundDoneText(data?.refund_payouts))
              setShowRefund(false); onChanged()
            } catch (e) { toast.error(apiError(e, 'Could not refund this money')) }
            finally { setBusy(false) }
          }}
        />
      )}

      {doneFor && (
        <RefundDoneDialog
          amountText={formatCurrency(doneFor.amount)} busy={busy} onClose={() => setDoneFor(null)}
          onSubmit={(d) => {
            const p = doneFor
            setDoneFor(null)
            run(() => salesApi.markRefundDone(p.id, d, newIdempotencyKey()), 'Refund confirmed', 'Could not confirm this refund')
          }}
        />
      )}
    </div>
  )
}
