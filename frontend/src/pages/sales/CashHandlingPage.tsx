/**
 * Cash handling: the places where money is in transit.
 *
 *  - Cheques to bank      cheques taken but not yet banked ("Undeposited funds"). Bank several in one
 *                         go so the entry matches the paying-in slip. Mark a cheque that bounced.
 *  - Card payments        card and online payments the payment provider has not paid into your bank yet
 *                         ("Gateway clearing"). Record the provider's payout: the fee is the gap.
 *  - Tax withheld         tax your customers kept back from what they paid. Each one is flagged
 *                         "credit note outstanding" until the customer's WHT credit note arrives.
 *
 * Everything here needs an internet connection (it moves money between accounts), and says so.
 */
import { useCallback, useEffect, useState } from 'react'
import { AlertTriangle, CheckCircle, Landmark, Loader2, RefreshCw } from 'lucide-react'
import toast from 'react-hot-toast'
import { cashApi } from '@/services/api'
import { promptDialog } from '@/lib/dialog'
import { formatCurrency, formatDate, stripCommas } from '@/lib/utils'
import { subtractAmounts, sumAmounts, toKobo } from '@/lib/decimalMoney'
import { useAuthStore } from '@/store/authStore'
import { useDataRefresh } from '@/hooks/useDataRefresh'
import AmountInput from '@/components/AmountInput'
import DateInput from '@/components/DateInput'
import type { ChequeRow, UnsettledGatewayRow, WithholdingRow } from '@/types'

type Tab = 'cheques' | 'card' | 'tax'

const ROLE_RANK: Record<string, number> = { owner: 100, admin: 80, manager: 60, accountant: 40, staff: 20, viewer: 10 }

const card = { background: 'var(--ds-card)', border: '1.5px solid var(--ds-card-bd)' } as const

function apiMessage(e: unknown, fallback: string): string {
  const data = (e as { response?: { data?: { error?: unknown; detail?: unknown } } })?.response?.data
  const msg = data?.error ?? data?.detail
  return typeof msg === 'string' && msg ? msg : fallback
}

function OfflineNote() {
  return (
    <p className="text-sm rounded-lg px-3 py-2" role="status"
      style={{ color: 'var(--ds-warn)', background: 'color-mix(in srgb, var(--ds-warn) 12%, transparent)' }}>
      You are offline. These actions move money between your accounts, so they need an internet connection.
      Connect and try again.
    </p>
  )
}

function Empty({ text }: { text: string }) {
  return (
    <div className="rounded-xl p-8 text-center" style={card}>
      <CheckCircle size={36} className="mx-auto mb-2" style={{ color: 'var(--ds-good)' }} />
      <p className="text-sm" style={{ color: 'var(--ds-muted)' }}>{text}</p>
    </div>
  )
}

// ── Cheques ──────────────────────────────────────────────────────────────────
function ChequesTab({ rank, online }: { rank: number; online: boolean }) {
  const [rows, setRows] = useState<ChequeRow[]>([])
  const [loading, setLoading] = useState(true)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [slipTotal, setSlipTotal] = useState('')
  const [slipRef, setSlipRef] = useState('')
  const [slipDate, setSlipDate] = useState('')
  const [saving, setSaving] = useState(false)
  const [bounce, setBounce] = useState<ChequeRow | null>(null)
  const [bounceReason, setBounceReason] = useState('')
  const [bounceCharge, setBounceCharge] = useState('')
  const canBank = rank >= ROLE_RANK.accountant

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await cashApi.undepositedCheques()
      setRows(res.data.results ?? [])
      setPicked(new Set())
    } catch { toast.error('Could not load the cheques') } finally { setLoading(false) }
  }, [])
  useEffect(() => { load() }, [load])
  useDataRefresh(load)

  const pickedTotal = sumAmounts(rows.filter((r) => picked.has(r.id)).map((r) => r.amount))
  const slipMismatch = !!slipTotal && toKobo(stripCommas(slipTotal)) !== toKobo(pickedTotal)

  const deposit = async () => {
    if (!online) { toast.error('Banking cheques needs an internet connection.'); return }
    if (picked.size === 0) { toast.error('Tick the cheques that are on the paying-in slip'); return }
    setSaving(true)
    try {
      await cashApi.depositCheques({
        payment_ids: [...picked],
        ...(slipTotal ? { slip_total: stripCommas(slipTotal) } : {}),
        ...(slipRef ? { slip_reference: slipRef } : {}),
        ...(slipDate ? { deposit_date: slipDate } : {}),
      })
      toast.success('Bank deposit recorded')
      setSlipTotal(''); setSlipRef(''); setSlipDate('')
      load()
    } catch (e) { toast.error(apiMessage(e, 'Could not record the deposit')) } finally { setSaving(false) }
  }

  const submitBounce = async () => {
    if (!bounce) return
    if (!online) { toast.error('This needs an internet connection.'); return }
    setSaving(true)
    try {
      await cashApi.bounceCheque(bounce.id, {
        reason: bounceReason || undefined, bank_charge: bounceCharge ? stripCommas(bounceCharge) : undefined,
      })
      toast.success('Cheque marked as bounced. The customer owes the money again.')
      setBounce(null); setBounceReason(''); setBounceCharge('')
      load()
    } catch (e) { toast.error(apiMessage(e, 'Could not mark the cheque as bounced')) } finally { setSaving(false) }
  }

  if (loading) return <div className="p-8 text-center"><Loader2 className="animate-spin inline" /></div>
  return (
    <div className="space-y-4">
      {!online && <OfflineNote />}
      <p className="text-sm" style={{ color: 'var(--ds-muted)' }}>
        A cheque is not in your bank until you take it there. It waits here, and your bank balance stays
        unchanged until you make a bank deposit.
      </p>
      {rows.length === 0 ? <Empty text="No cheques are waiting to be banked." /> : (
        <div className="rounded-xl overflow-hidden" style={card}>
          <table className="w-full text-sm">
            <thead>
              <tr className="text-xs text-left" style={{ color: 'var(--ds-muted)' }}>
                {canBank && <th className="px-3 py-2 w-8" />}
                <th className="px-3 py-2">Invoice</th><th className="px-3 py-2">Customer</th>
                <th className="px-3 py-2">Cheque no.</th><th className="px-3 py-2">Received</th>
                <th className="px-3 py-2 text-right">Amount</th>{canBank && <th className="px-3 py-2" />}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.id} className="border-t" style={{ borderColor: 'var(--ds-card-bd)', color: 'var(--ds-title)' }}>
                  {canBank && (
                    <td className="px-3 py-2">
                      <input type="checkbox" aria-label={`Include cheque ${r.cheque_number || r.invoice_number}`}
                        checked={picked.has(r.id)}
                        onChange={(e) => setPicked((p) => { const n = new Set(p); if (e.target.checked) n.add(r.id); else n.delete(r.id); return n })} />
                    </td>
                  )}
                  <td className="px-3 py-2">{r.invoice_number}</td>
                  <td className="px-3 py-2">{r.customer_name}</td>
                  <td className="px-3 py-2">{r.cheque_number || '—'}</td>
                  <td className="px-3 py-2">{formatDate(r.received_at)}</td>
                  <td className="px-3 py-2 text-right">{formatCurrency(r.amount)}</td>
                  {canBank && (
                    <td className="px-3 py-2 text-right">
                      <button className="btn-ghost text-xs px-2 py-1" onClick={() => setBounce(r)}>Bounced</button>
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {canBank && rows.length > 0 && (
        <div className="rounded-xl p-4 space-y-3" style={card}>
          <h2 className="text-sm font-medium" style={{ color: 'var(--ds-title)' }}>Make bank deposit</h2>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Total on your paying-in slip (optional)</label>
              <AmountInput className="input w-full" value={slipTotal} onChange={setSlipTotal} placeholder="0.00" />
            </div>
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Slip number (optional)</label>
              <input className="input w-full" value={slipRef} onChange={(e) => setSlipRef(e.target.value)} />
            </div>
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Date banked</label>
              <DateInput value={slipDate} onChange={setSlipDate} />
            </div>
          </div>
          <p className="text-sm" style={{ color: 'var(--ds-title)' }}>
            {picked.size} cheque{picked.size === 1 ? '' : 's'} ticked, totalling <strong>{formatCurrency(pickedTotal)}</strong>.
          </p>
          {slipMismatch && (
            <p className="text-sm flex items-center gap-2" role="alert" style={{ color: 'var(--ds-warn)' }}>
              <AlertTriangle size={14} /> The ticked cheques add up to {formatCurrency(pickedTotal)}, but the slip says{' '}
              {formatCurrency(stripCommas(slipTotal))}. Check which cheques are on the slip.
            </p>
          )}
          <button className="btn-primary px-4 py-2 inline-flex items-center gap-2" onClick={deposit}
            disabled={saving || picked.size === 0 || !online}>
            {saving ? <Loader2 size={15} className="animate-spin" /> : <Landmark size={15} />} Bank these cheques
          </button>
        </div>
      )}

      {bounce && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4" style={{ background: 'rgba(0,0,0,0.5)' }}
          role="dialog" aria-modal="true" aria-label="Cheque bounced">
          <div className="rounded-xl p-5 w-full max-w-md space-y-3" style={{ ...card, background: 'var(--ds-card)' }}>
            <h2 className="font-medium" style={{ color: 'var(--ds-title)' }}>
              Cheque {bounce.cheque_number || ''} for {formatCurrency(bounce.amount)} bounced
            </h2>
            <p className="text-sm" style={{ color: 'var(--ds-muted)' }}>
              The customer will owe {formatCurrency(bounce.gross_amount)} on {bounce.invoice_number} again.
            </p>
            <input className="input w-full" placeholder="What the bank said (optional)" value={bounceReason}
              onChange={(e) => setBounceReason(e.target.value)} />
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Bank charge for the bounced cheque (optional)</label>
              <AmountInput className="input w-full" value={bounceCharge} onChange={setBounceCharge} placeholder="0.00" />
            </div>
            <div className="flex justify-end gap-2">
              <button className="btn-ghost px-3 py-2" onClick={() => setBounce(null)}>Cancel</button>
              <button className="btn-primary px-3 py-2" onClick={submitBounce} disabled={saving || !online}>
                {saving ? <Loader2 size={15} className="animate-spin" /> : 'Mark as bounced'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

// ── Card payments ────────────────────────────────────────────────────────────
function CardTab({ rank, online }: { rank: number; online: boolean }) {
  const [rows, setRows] = useState<UnsettledGatewayRow[]>([])
  const [loading, setLoading] = useState(true)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [net, setNet] = useState('')
  const [reference, setReference] = useState('')
  const [date, setDate] = useState('')
  const [saving, setSaving] = useState(false)
  const canSettle = rank >= ROLE_RANK.accountant

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await cashApi.unsettledGateway()
      setRows(res.data.results ?? [])
      setPicked(new Set())
    } catch { toast.error('Could not load the card payments') } finally { setLoading(false) }
  }, [])
  useEffect(() => { load() }, [load])
  useDataRefresh(load)

  const gross = sumAmounts(rows.filter((r) => picked.has(r.id)).map((r) => r.amount))
  const netClean = stripCommas(net)
  const fee = subtractAmounts(gross, netClean || '0')
  const feeNegative = toKobo(fee) < 0n

  const settle = async () => {
    if (!online) { toast.error('Recording a payout needs an internet connection.'); return }
    if (picked.size === 0 || !netClean) { toast.error('Tick the payments and enter what reached your bank'); return }
    setSaving(true)
    try {
      await cashApi.settleGateway({
        payment_ids: [...picked], net_amount: netClean,
        ...(reference ? { reference } : {}), ...(date ? { settlement_date: date } : {}),
      })
      toast.success('Payout recorded')
      setNet(''); setReference(''); setDate('')
      load()
    } catch (e) { toast.error(apiMessage(e, 'Could not record the payout')) } finally { setSaving(false) }
  }

  if (loading) return <div className="p-8 text-center"><Loader2 className="animate-spin inline" /></div>
  return (
    <div className="space-y-4">
      {!online && <OfflineNote />}
      <p className="text-sm" style={{ color: 'var(--ds-muted)' }}>
        When a customer pays by card or online, the payment provider holds the money and pays you later, after
        taking its fee. Those payments wait here until you record the payout.
      </p>
      {rows.length === 0 ? <Empty text="Every card payment has been settled into your bank." /> : (
        <div className="rounded-xl overflow-hidden" style={card}>
          <table className="w-full text-sm">
            <thead>
              <tr className="text-xs text-left" style={{ color: 'var(--ds-muted)' }}>
                {canSettle && <th className="px-3 py-2 w-8" />}
                <th className="px-3 py-2">Invoice</th><th className="px-3 py-2">Customer</th>
                <th className="px-3 py-2">Provider</th><th className="px-3 py-2">Paid on</th>
                <th className="px-3 py-2 text-right">Amount</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.id} className="border-t" style={{ borderColor: 'var(--ds-card-bd)', color: 'var(--ds-title)' }}>
                  {canSettle && (
                    <td className="px-3 py-2">
                      <input type="checkbox" aria-label={`Include payment on ${r.invoice_number}`} checked={picked.has(r.id)}
                        onChange={(e) => setPicked((p) => { const n = new Set(p); if (e.target.checked) n.add(r.id); else n.delete(r.id); return n })} />
                    </td>
                  )}
                  <td className="px-3 py-2">{r.invoice_number}</td>
                  <td className="px-3 py-2">{r.customer_name}</td>
                  <td className="px-3 py-2 capitalize">{r.provider || '—'}</td>
                  <td className="px-3 py-2">{formatDate(r.received_at)}</td>
                  <td className="px-3 py-2 text-right">{formatCurrency(r.amount)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {canSettle && rows.length > 0 && (
        <div className="rounded-xl p-4 space-y-3" style={card}>
          <h2 className="text-sm font-medium" style={{ color: 'var(--ds-title)' }}>Record a payout</h2>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Amount that reached your bank</label>
              <AmountInput className="input w-full" value={net} onChange={setNet} placeholder="0.00" />
            </div>
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Payout reference (optional)</label>
              <input className="input w-full" value={reference} onChange={(e) => setReference(e.target.value)} />
            </div>
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Date paid</label>
              <DateInput value={date} onChange={setDate} />
            </div>
          </div>
          <p className="text-sm" style={{ color: 'var(--ds-title)' }}>
            {picked.size} payment{picked.size === 1 ? '' : 's'} ticked, totalling <strong>{formatCurrency(gross)}</strong>.
            {netClean && !feeNegative && <> The provider's fee is <strong>{formatCurrency(fee)}</strong>.</>}
          </p>
          {feeNegative && (
            <p className="text-sm flex items-center gap-2" role="alert" style={{ color: 'var(--ds-warn)' }}>
              <AlertTriangle size={14} /> Your bank received more than the ticked payments. Tick every payment this payout covers.
            </p>
          )}
          <button className="btn-primary px-4 py-2 inline-flex items-center gap-2" onClick={settle}
            disabled={saving || picked.size === 0 || !netClean || feeNegative || !online}>
            {saving ? <Loader2 size={15} className="animate-spin" /> : <Landmark size={15} />} Record payout
          </button>
        </div>
      )}
    </div>
  )
}

// ── Tax withheld by customers ────────────────────────────────────────────────
function TaxTab({ rank, online }: { rank: number; online: boolean }) {
  const [rows, setRows] = useState<WithholdingRow[]>([])
  const [total, setTotal] = useState('0')
  const [months, setMonths] = useState(12)
  const [loading, setLoading] = useState(true)
  const [showAll, setShowAll] = useState(false)
  const [support, setSupport] = useState<WithholdingRow | null>(null)
  const [certRef, setCertRef] = useState('')
  const [certDate, setCertDate] = useState('')
  const [certTin, setCertTin] = useState('')
  const [saving, setSaving] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await cashApi.withholdings(showAll ? {} : { status: 'outstanding' })
      setRows(res.data.results ?? []); setTotal(res.data.outstanding_total ?? '0'); setMonths(res.data.write_off_months ?? 12)
    } catch { toast.error('Could not load the tax withheld list') } finally { setLoading(false) }
  }, [showAll])
  useEffect(() => { load() }, [load])
  useDataRefresh(load)

  const submitSupport = async () => {
    if (!support) return
    if (!online) { toast.error('This needs an internet connection.'); return }
    if (!certRef.trim()) { toast.error("Enter the number on the customer's credit note"); return }
    setSaving(true)
    try {
      await cashApi.supportWithholding(support.id, {
        certificate_reference: certRef.trim(),
        ...(certDate ? { certificate_date: certDate } : {}), ...(certTin ? { payer_tin: certTin } : {}),
      })
      toast.success('Credit note recorded. The tax now counts against your income tax.')
      setSupport(null); setCertRef(''); setCertDate(''); setCertTin('')
      load()
    } catch (e) { toast.error(apiMessage(e, 'Could not record the credit note')) } finally { setSaving(false) }
  }

  const writeOff = async (r: WithholdingRow) => {
    if (!online) { toast.error('This needs an internet connection.'); return }
    const reason = await promptDialog(
      `Write off ${formatCurrency(r.amount)} of tax withheld by ${r.customer_name}? The credit note never came, so it will be charged as a tax cost. Say why.`,
      { confirmText: 'Write off', multiline: true, placeholder: 'For example: customer closed down, no credit note after 12 months' })
    if (!reason) return
    try {
      await cashApi.writeOffWithholding(r.id, reason)
      toast.success('Written off')
      load()
    } catch (e) { toast.error(apiMessage(e, 'Could not write it off')) }
  }

  if (loading) return <div className="p-8 text-center"><Loader2 className="animate-spin inline" /></div>
  return (
    <div className="space-y-4">
      {!online && <OfflineNote />}
      <p className="text-sm" style={{ color: 'var(--ds-muted)' }}>
        Some customers keep back part of what they owe as tax and pay the rest to the tax office for you. They
        must give you a WHT credit note. Until it arrives you hold <strong style={{ color: 'var(--ds-title)' }}>{formatCurrency(total)}</strong> of
        tax that you cannot use yet.
      </p>
      <label className="text-sm flex items-center gap-2" style={{ color: 'var(--ds-title)' }}>
        <input type="checkbox" checked={showAll} onChange={(e) => setShowAll(e.target.checked)} /> Show the ones already dealt with
      </label>
      {rows.length === 0 ? <Empty text="No tax withheld by customers is waiting for a credit note." /> : (
        <div className="rounded-xl overflow-x-auto" style={card}>
          <table className="w-full text-sm">
            <thead>
              <tr className="text-xs text-left" style={{ color: 'var(--ds-muted)' }}>
                <th className="px-3 py-2">Invoice</th><th className="px-3 py-2">Customer</th><th className="px-3 py-2">Date</th>
                <th className="px-3 py-2 text-right">Rate</th><th className="px-3 py-2 text-right">Tax withheld</th>
                <th className="px-3 py-2">Status</th><th className="px-3 py-2" />
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.id} className="border-t" style={{ borderColor: 'var(--ds-card-bd)', color: 'var(--ds-title)' }}>
                  <td className="px-3 py-2">{r.invoice_number}</td>
                  <td className="px-3 py-2">{r.customer_name}</td>
                  <td className="px-3 py-2">{formatDate(r.withheld_on)}</td>
                  <td className="px-3 py-2 text-right">{Number(r.rate_percent)}%</td>
                  <td className="px-3 py-2 text-right">{formatCurrency(r.amount)}</td>
                  <td className="px-3 py-2">
                    {r.credit_note_outstanding
                      ? <span className="text-xs px-2 py-0.5 rounded" style={{ color: 'var(--ds-warn)', background: 'color-mix(in srgb, var(--ds-warn) 14%, transparent)' }}>WHT credit note outstanding</span>
                      : <span className="text-xs" style={{ color: 'var(--ds-muted)' }}>{r.status_label}{r.certificate_reference ? ` (${r.certificate_reference})` : ''}</span>}
                  </td>
                  <td className="px-3 py-2 text-right whitespace-nowrap">
                    {r.credit_note_outstanding && rank >= ROLE_RANK.accountant && (
                      <button className="btn-ghost text-xs px-2 py-1 mr-1" onClick={() => setSupport(r)}>Credit note arrived</button>
                    )}
                    {r.credit_note_outstanding && rank >= ROLE_RANK.manager && (
                      <button className="btn-ghost text-xs px-2 py-1" disabled={!r.can_write_off}
                        title={r.can_write_off ? 'Write this off' : `You can write this off from ${formatDate(r.write_off_due_date)} (${months} months after the payment)`}
                        onClick={() => writeOff(r)}>Write off</button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {support && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4" style={{ background: 'rgba(0,0,0,0.5)' }}
          role="dialog" aria-modal="true" aria-label="Credit note arrived">
          <div className="rounded-xl p-5 w-full max-w-md space-y-3" style={card}>
            <h2 className="font-medium" style={{ color: 'var(--ds-title)' }}>
              {support.customer_name} sent the credit note for {formatCurrency(support.amount)}
            </h2>
            <input className="input w-full" placeholder="Credit note number" value={certRef} onChange={(e) => setCertRef(e.target.value)} />
            <div>
              <label className="text-xs" style={{ color: 'var(--ds-muted)' }}>Date on the credit note</label>
              <DateInput value={certDate} onChange={setCertDate} />
            </div>
            <input className="input w-full" placeholder="Customer's TIN (optional)" value={certTin} onChange={(e) => setCertTin(e.target.value)} />
            <div className="flex justify-end gap-2">
              <button className="btn-ghost px-3 py-2" onClick={() => setSupport(null)}>Cancel</button>
              <button className="btn-primary px-3 py-2" onClick={submitSupport} disabled={saving || !online}>
                {saving ? <Loader2 size={15} className="animate-spin" /> : 'Save'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

export default function CashHandlingPage() {
  const [tab, setTab] = useState<Tab>('cheques')
  const memberRole = useAuthStore((s) => s.memberRole)
  const isSuperuser = useAuthStore((s) => s.user?.is_superuser)
  const rank = isSuperuser ? 100 : ROLE_RANK[memberRole ?? ''] ?? 0
  const [online, setOnline] = useState(() => navigator.onLine)
  useEffect(() => {
    const on = () => setOnline(true)
    const off = () => setOnline(false)
    window.addEventListener('online', on); window.addEventListener('offline', off)
    return () => { window.removeEventListener('online', on); window.removeEventListener('offline', off) }
  }, [])

  const tabs: Array<{ id: Tab; label: string }> = [
    { id: 'cheques', label: 'Cheques to bank' },
    { id: 'card', label: 'Card payments to settle' },
    { id: 'tax', label: 'Tax withheld by customers' },
  ]
  return (
    <div className="p-6 space-y-5">
      <div>
        <h1 className="text-xl font-semibold" style={{ color: 'var(--ds-title)' }}>Cash handling</h1>
        <p className="text-sm mt-0.5" style={{ color: 'var(--ds-muted)' }}>
          Money that has been paid to you but is not in your bank yet.
        </p>
      </div>
      <div className="flex gap-1 flex-wrap" role="tablist">
        {tabs.map((t) => (
          <button key={t.id} role="tab" aria-selected={tab === t.id} onClick={() => setTab(t.id)}
            className={tab === t.id ? 'btn-primary px-3 py-1.5 text-sm' : 'btn-ghost px-3 py-1.5 text-sm'}>
            {t.label}
          </button>
        ))}
        <button className="btn-ghost px-2 py-1.5 ml-auto" aria-label="Refresh" onClick={() => window.dispatchEvent(new CustomEvent('audity:data-changed'))}>
          <RefreshCw size={14} />
        </button>
      </div>
      {tab === 'cheques' && <ChequesTab rank={rank} online={online} />}
      {tab === 'card' && <CardTab rank={rank} online={online} />}
      {tab === 'tax' && <TaxTab rank={rank} online={online} />}
    </div>
  )
}
