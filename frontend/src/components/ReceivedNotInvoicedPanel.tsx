import { useCallback, useEffect, useState } from 'react'
import { Loader2, X, Package } from 'lucide-react'
import toast from 'react-hot-toast'
import { purchaseApi, bypassNextGets } from '@/services/api'
import { formatCurrency, formatDate, apiErrorMessage } from '@/lib/utils'
import VatExcessReasonField, { isVatExcessRefusal, vatExcessReasonOk } from '@/components/VatExcessReasonField'
import DateInput from '@/components/DateInput'
import { FieldTooltip } from '@/components/FieldTooltip'

/**
 * Goods that arrived before the supplier's invoice (Goods Received Not Invoiced).
 * No VAT is booked for them. This list shows them, and "Record invoice" books the supplier's
 * invoice against them: the goods value is cleared, the VAT is claimed (or added to cost) and
 * the amount owed is booked.
 */

interface Row {
  purchase_order_id: string
  po_number: string
  supplier_name: string
  first_received_on: string | null
  days_waiting: number | null
  value_not_invoiced: string
}

interface ProposalLine {
  po_item_id: string
  product_name: string
  quantity: string
  unit_cost: string
  line_net: string
  vat_amount: string
  default_claimable: boolean
  default_reason_text: string
}

interface LineEdit { include: boolean; quantity: string; unit_cost: string; vat_amount: string; claimable: '' | 'yes' | 'no'; vat_excess_reason?: string }

const today = () => new Date().toISOString().split('T')[0]
const inThirtyDays = () => new Date(Date.now() + 30 * 86400000).toISOString().split('T')[0]

export default function ReceivedNotInvoicedPanel({ refreshKey, onChanged }: { refreshKey?: number; onChanged?: () => void }) {
  const [rows, setRows] = useState<Row[]>([])
  const [total, setTotal] = useState('0')
  const [loaded, setLoaded] = useState(false)
  const [open, setOpen] = useState<Row | null>(null)

  const load = useCallback(() => {
    purchaseApi.receivedNotInvoiced()
      .then((r) => { setRows(r.data?.results ?? []); setTotal(r.data?.total_value ?? '0') })
      .catch(() => { /* a failed read just hides the panel; the purchases list still works */ })
      .finally(() => setLoaded(true))
  }, [])
  useEffect(() => { load() }, [load, refreshKey])

  if (!loaded || rows.length === 0) return null
  return (
    <div className="card p-4 space-y-3" data-testid="received-not-invoiced">
      <div className="flex items-center gap-2">
        <Package size={16} className="text-amber-400" />
        <h3 className="text-sm font-semibold text-white">Goods received, supplier invoice not recorded yet</h3>
        <span className="ml-auto text-sm font-mono text-white">{formatCurrency(total)}</span>
      </div>
      <p className="text-xs text-slate-400">
        These goods are in your stock and owed to the supplier on paper, but no VAT is booked until you record their invoice.
      </p>
      <div className="divide-y divide-surface-700">
        {rows.map((r) => (
          <div key={r.purchase_order_id} className="flex items-center gap-3 py-2 text-sm">
            <span className="font-mono text-brand-400">{r.po_number}</span>
            <span className="text-slate-300 truncate">{r.supplier_name}</span>
            <span className="text-xs text-slate-500">
              {r.first_received_on ? `received ${formatDate(r.first_received_on)}` : ''}{r.days_waiting != null ? ` (${r.days_waiting} days ago)` : ''}
            </span>
            <span className="ml-auto font-mono text-white">{formatCurrency(r.value_not_invoiced)}</span>
            <button className="btn-secondary text-xs" onClick={() => setOpen(r)}>Record invoice</button>
          </div>
        ))}
      </div>
      {open && (
        <RecordInvoiceModal
          row={open}
          onClose={() => setOpen(null)}
          onDone={() => { setOpen(null); bypassNextGets(); load(); onChanged?.() }}
        />
      )}
    </div>
  )
}

function RecordInvoiceModal({ row, onClose, onDone }: { row: Row; onClose: () => void; onDone: () => void }) {
  const [lines, setLines] = useState<ProposalLine[]>([])
  const [edits, setEdits] = useState<Record<string, LineEdit>>({})
  const [reference, setReference] = useState('')
  const [issue, setIssue] = useState(today())
  const [due, setDue] = useState(inThirtyDays())
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  // set when the server says the VAT is above the standard rate: then each line asks why
  const [needReason, setNeedReason] = useState(false)

  useEffect(() => {
    purchaseApi.invoiceProposal(row.purchase_order_id).then((r) => {
      const ls: ProposalLine[] = r.data?.lines ?? []
      setLines(ls)
      setEdits(Object.fromEntries(ls.map((l) => [l.po_item_id, { include: true, quantity: l.quantity, unit_cost: l.unit_cost, vat_amount: l.vat_amount, claimable: '' as const }])))
    }).catch(() => toast.error('Could not load the order lines')).finally(() => setLoading(false))
  }, [row.purchase_order_id])

  const setEdit = (id: string, patch: Partial<LineEdit>) => setEdits((e) => ({ ...e, [id]: { ...e[id], ...patch } }))

  const save = async () => {
    const chosen = lines.filter((l) => edits[l.po_item_id]?.include)
    if (chosen.length === 0) { toast.error('Choose at least one line'); return }
    if (needReason && chosen.some((l) => parseFloat(edits[l.po_item_id]?.vat_amount || '0') > 0 && !vatExcessReasonOk(edits[l.po_item_id]?.vat_excess_reason ?? ''))) {
      toast.error('Say why the VAT is higher than the standard rate (at least 5 characters)'); return
    }
    setSaving(true)
    try {
      await purchaseApi.recordInvoice(row.purchase_order_id, {
        issue_date: issue, due_date: due, reference,
        lines: chosen.map((l) => {
          const e = edits[l.po_item_id]
          const priceChanged = e.unit_cost !== l.unit_cost
          return {
            po_item_id: l.po_item_id,
            quantity: e.quantity,
            ...(priceChanged ? { unit_cost: e.unit_cost } : {}),
            vat_amount: e.vat_amount || '0',
            ...(e.vat_excess_reason?.trim() ? { vat_excess_reason: e.vat_excess_reason.trim() } : {}),
            ...(e.claimable === 'no' ? { vat_claimable: false, vat_reason: 'other' } : e.claimable === 'yes' ? { vat_claimable: true } : {}),
          }
        }),
      })
      toast.success('Supplier invoice recorded')
      onDone()
    } catch (err: unknown) {
      const msg = apiErrorMessage(err, 'Could not record the invoice')
      if (isVatExcessRefusal(msg)) setNeedReason(true)     // the reason box appears; the server's words stay on screen
      toast.error(msg)
    } finally { setSaving(false) }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={onClose} />
      <div className="relative card w-full max-w-3xl p-6 space-y-4 max-h-[90vh] overflow-y-auto">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-lg font-bold text-white">Record supplier invoice</h2>
            <p className="text-xs text-slate-400">{row.po_number} · {row.supplier_name}</p>
          </div>
          <button onClick={onClose} aria-label="Close" className="text-slate-400 hover:text-white"><X size={20} /></button>
        </div>
        <div className="grid grid-cols-3 gap-3">
          <div>
            <label className="text-xs text-slate-400 mb-1 block">Supplier invoice number<FieldTooltip text="Needed for the input VAT to count when we do not know if the supplier is VAT registered." /></label>
            <input className="input" value={reference} onChange={(e) => setReference(e.target.value)} />
          </div>
          <div>
            <label className="text-xs text-slate-400 mb-1 block">Invoice date</label>
            <DateInput value={issue} onChange={setIssue} />
          </div>
          <div>
            <label className="text-xs text-slate-400 mb-1 block">Due date</label>
            <DateInput value={due} onChange={setDue} />
          </div>
        </div>
        {loading ? <Loader2 className="animate-spin text-slate-400" /> : (
          <div className="space-y-2">
            <div className="grid grid-cols-[24px_1fr_70px_100px_100px_150px] gap-2 text-[11px] text-slate-500 uppercase tracking-wider px-1">
              <span /><span>Product</span><span>Qty</span><span>Price</span><span>VAT</span><span>VAT claimable?</span>
            </div>
            {lines.map((l) => {
              const e = edits[l.po_item_id]
              if (!e) return null
              return (
                <div key={l.po_item_id} className="grid grid-cols-[24px_1fr_70px_100px_100px_150px] gap-2 items-center" data-testid={`inv-line-${l.po_item_id}`}>
                  <input type="checkbox" className="accent-brand-500" checked={e.include} onChange={(ev) => setEdit(l.po_item_id, { include: ev.target.checked })} />
                  <span className="text-sm text-slate-200 truncate">{l.product_name}</span>
                  <input className="input py-1 text-xs" inputMode="decimal" value={e.quantity} max={l.quantity} onChange={(ev) => setEdit(l.po_item_id, { quantity: ev.target.value })} />
                  <input className="input py-1 text-xs" inputMode="decimal" value={e.unit_cost} onChange={(ev) => setEdit(l.po_item_id, { unit_cost: ev.target.value })} />
                  <input className="input py-1 text-xs" inputMode="decimal" value={e.vat_amount} onChange={(ev) => setEdit(l.po_item_id, { vat_amount: ev.target.value })} />
                  <select className="input py-1 text-xs" value={e.claimable} onChange={(ev) => setEdit(l.po_item_id, { claimable: ev.target.value as LineEdit['claimable'] })}>
                    <option value="">{l.default_claimable ? 'Let Audity decide (yes)' : 'Let Audity decide (no)'}</option>
                    <option value="yes">Yes</option>
                    <option value="no">No, add it to the cost</option>
                  </select>
                  {needReason && e.include && (
                    <VatExcessReasonField className="col-span-full" id={`vat-why-${l.po_item_id}`}
                      value={e.vat_excess_reason ?? ''} onChange={(v) => setEdit(l.po_item_id, { vat_excess_reason: v })} />
                  )}
                </div>
              )
            })}
            <p className="text-[11px] text-slate-500">
              The price starts as the price on your order. If the supplier charged a different price, change it: the difference goes into the cost of the stock.
              If the supplier is not VAT registered, or the VAT status is not known and the invoice number is missing, the VAT is added to the cost instead of claimed.
            </p>
          </div>
        )}
        <div className="flex gap-3">
          <button className="flex-1 py-2.5 rounded-xl border border-surface-600 text-slate-400 hover:text-white text-sm" onClick={onClose}>Cancel</button>
          <button className="btn-primary flex-1 py-2.5 justify-center disabled:opacity-50" onClick={save} disabled={saving || loading}>
            {saving ? <Loader2 size={16} className="animate-spin" /> : 'Record invoice'}
          </button>
        </div>
      </div>
    </div>
  )
}
