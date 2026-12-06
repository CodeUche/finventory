import { useCallback, useEffect, useState } from 'react'
import { Loader2, Plus, Trash2, Edit2, X } from 'lucide-react'
import toast from 'react-hot-toast'
import { whtScheduleApi, bypassNextGets } from '@/services/api'
import { confirmDialog, promptDialog } from '@/lib/dialog'
import { formatCurrency, formatDate, stripCommas } from '@/lib/utils'
import DateInput from '@/components/DateInput'
import AmountInput from '@/components/AmountInput'

/**
 * Withholding tax on what the business pays its suppliers.
 *   1. The rate schedule: editable, each row has a date it starts. Nothing is fixed in the program.
 *   2. The settings: the small-supplier limit, the no-TIN multiplier and the day tax is paid over.
 *   3. The tax withheld so far: pay it over (by the 21st) and note the credit note given to the supplier.
 */

/** The no-TIN multiplier must be a number from 1 to 3 (the server refuses anything else). Null when fine. */
export function noTinMultiplierError(v: string): string | null {
  const t = (v ?? '').trim()
  if (!/^\d+(\.\d+)?$/.test(t)) return 'Type a number from 1 to 3.'
  const n = Number(t)
  return n >= 1 && n <= 3 ? null : 'The multiplier must be from 1 to 3.'
}

interface Rate { id: string; payment_type: string; label: string; company_rate: string; individual_rate: string; effective_from: string; is_active: boolean; notes: string }
interface Settings { small_vendor_threshold: string; no_tin_multiplier: string; remit_by_day: number }
interface Deduction {
  id: string; bill_number: string; supplier_name: string; supplier_tin: string; payment_type_label: string
  rate_percent: string; rate_note: string; base_amount: string; wht_amount: string; net_paid: string
  deduction_date: string; due_date: string; status: 'withheld' | 'remitted'; overdue: boolean
  remittance_reference: string; certificate_number: string; certificate_issued_on: string | null
}
interface Summary { to_pay_over: string; count: number; overdue_amount: string; overdue_count: number; next_due_date: string | null; certificates_outstanding: number }

const today = () => new Date().toISOString().split('T')[0]
const errText = (e: unknown, fallback: string) => {
  const d = (e as { response?: { data?: Record<string, unknown> } })?.response?.data
  if (!d) return fallback
  if (typeof d.error === 'string') return d.error
  const first = Object.values(d)[0]
  return Array.isArray(first) ? String(first[0]) : typeof first === 'string' ? first : fallback
}

export default function WhtPurchasesSection() {
  const [rates, setRates] = useState<Rate[]>([])
  const [note, setNote] = useState('')
  const [settings, setSettings] = useState<Settings | null>(null)
  const [deductions, setDeductions] = useState<Deduction[]>([])
  const [summary, setSummary] = useState<Summary | null>(null)
  const [loading, setLoading] = useState(true)
  const [picked, setPicked] = useState<Record<string, boolean>>({})
  const [remit, setRemit] = useState({ remitted_on: today(), reference: '', method: 'bank_transfer' })
  const [saving, setSaving] = useState(false)
  const [editing, setEditing] = useState<Partial<Rate> | null>(null)

  const load = useCallback(async () => {
    try {
      const [r, s, d, sm] = await Promise.all([
        whtScheduleApi.list(), whtScheduleApi.settings(), whtScheduleApi.deductions(), whtScheduleApi.summary(),
      ])
      setRates(r.data?.results ?? []); setNote(r.data?.note ?? '')
      setSettings(s.data); setDeductions(d.data?.results ?? d.data ?? []); setSummary(sm.data)
    } catch (e) { toast.error(errText(e, 'Could not load withholding tax')) }
    finally { setLoading(false) }
  }, [])
  useEffect(() => { void load() }, [load])

  const saveRate = async () => {
    if (!editing) return
    setSaving(true)
    try {
      const body = {
        payment_type: editing.payment_type, label: editing.label, company_rate: editing.company_rate,
        individual_rate: editing.individual_rate, effective_from: editing.effective_from, is_active: editing.is_active ?? true,
      }
      if (editing.id) await whtScheduleApi.update(editing.id, body); else await whtScheduleApi.create(body)
      toast.success('Rate saved'); setEditing(null); bypassNextGets(); void load()
    } catch (e) { toast.error(errText(e, 'Could not save the rate')) }
    finally { setSaving(false) }
  }

  const saveSettings = async (patch: Partial<Settings>) => {
    try { const r = await whtScheduleApi.updateSettings(patch); setSettings(r.data); toast.success('Saved') }
    catch (e) { toast.error(errText(e, 'Could not save')) }
  }

  const ids = Object.keys(picked).filter((k) => picked[k])
  const pickedTotal = deductions.filter((d) => picked[d.id]).reduce((s, d) => s + parseFloat(d.wht_amount), 0)

  const payOver = async () => {
    if (ids.length === 0) { toast.error('Tick the deductions you are paying over'); return }
    if (!remit.reference.trim()) { toast.error('Enter the payment reference from the tax authority'); return }
    setSaving(true)
    try {
      await whtScheduleApi.remit({ deduction_ids: ids, ...remit })
      toast.success('Tax paid over and recorded'); setPicked({}); setRemit({ ...remit, reference: '' }); bypassNextGets(); void load()
    } catch (e) { toast.error(errText(e, 'Could not record the payment')) }
    finally { setSaving(false) }
  }

  const credit = async (d: Deduction) => {
    const number = await promptDialog('Credit note number given to ' + d.supplier_name)
    if (!number) return
    try { await whtScheduleApi.certificate(d.id, { certificate_number: number }); toast.success('Saved'); void load() }
    catch (e) { toast.error(errText(e, 'Could not save')) }
  }

  if (loading) return <div className="card p-6 text-slate-500 flex items-center gap-2"><Loader2 className="animate-spin" size={16} /> Loading…</div>

  const open = deductions.filter((d) => d.status === 'withheld')
  return (
    <div className="space-y-6" data-testid="wht-purchases">
      <div>
        <h2 className="text-white font-semibold">Tax you withhold from suppliers</h2>
        <p className="text-slate-500 text-xs mt-0.5">When you pay a supplier you can keep part of the payment as withholding tax and pay it to the tax authority by the {settings?.remit_by_day ?? 21}th of the next month. The rate is applied to the payment without VAT.</p>
      </div>

      {summary && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
          <div className="rounded-lg bg-surface-800/60 p-3"><p className="text-slate-500">Still to pay over</p><p className="font-mono text-white">{formatCurrency(summary.to_pay_over)}</p></div>
          <div className="rounded-lg bg-surface-800/60 p-3"><p className="text-slate-500">Late ({summary.overdue_count})</p><p className={`font-mono ${summary.overdue_count ? 'text-red-400' : 'text-white'}`}>{formatCurrency(summary.overdue_amount)}</p></div>
          <div className="rounded-lg bg-surface-800/60 p-3"><p className="text-slate-500">Next date</p><p className="font-mono text-white">{summary.next_due_date ? formatDate(summary.next_due_date) : '-'}</p></div>
          <div className="rounded-lg bg-surface-800/60 p-3"><p className="text-slate-500">Credit notes to give</p><p className="font-mono text-white">{summary.certificates_outstanding}</p></div>
        </div>
      )}

      {/* Rate schedule */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-white">Rate schedule</h3>
          <button className="btn-primary flex items-center gap-2 text-sm" onClick={() => setEditing({ payment_type: '', label: '', company_rate: '', individual_rate: '', effective_from: today(), is_active: true })}><Plus size={14} /> Add a rate</button>
        </div>
        <p className="text-xs text-slate-500">{note} To change a rate from a date, add a new row for the same kind of payment with that date. The newest row that has started is used.</p>
        <div className="card overflow-x-auto">
          <table className="w-full text-sm">
            <thead><tr className="border-b border-surface-700">{['Kind of payment', 'Company', 'Individual', 'Starts', 'Status', ''].map((h) => <th key={h} className="px-4 py-3 text-left text-xs font-semibold text-slate-400 uppercase tracking-wider">{h}</th>)}</tr></thead>
            <tbody className="divide-y divide-surface-700">
              {rates.map((r) => (
                <tr key={r.id} className="table-row">
                  <td className="px-4 py-3 text-white">{r.label}<span className="block text-[11px] text-slate-500 font-mono">{r.payment_type}</span></td>
                  <td className="px-4 py-3 font-mono">{parseFloat(r.company_rate)}%</td>
                  <td className="px-4 py-3 font-mono">{parseFloat(r.individual_rate)}%</td>
                  <td className="px-4 py-3">{formatDate(r.effective_from)}</td>
                  <td className="px-4 py-3"><span className={r.is_active ? 'badge-green' : 'badge-slate'}>{r.is_active ? 'On' : 'Off'}</span></td>
                  <td className="px-4 py-3">
                    <div className="flex gap-2 justify-end">
                      <button aria-label={`Edit ${r.label}`} onClick={() => setEditing(r)} className="p-1.5 text-slate-500 hover:text-white rounded-lg"><Edit2 size={14} /></button>
                      <button aria-label={`Delete ${r.label}`} onClick={async () => { if (!(await confirmDialog(`Delete this rate row for "${r.label}"?`))) return; try { await whtScheduleApi.remove(r.id); toast.success('Deleted'); bypassNextGets(); void load() } catch (e) { toast.error(errText(e, 'Could not delete')) } }} className="p-1.5 text-slate-500 hover:text-red-400 rounded-lg"><Trash2 size={14} /></button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {/* Settings */}
      {settings && (
        <div className="card p-4 grid grid-cols-1 md:grid-cols-3 gap-4" data-testid="wht-settings">
          <div>
            <label className="text-xs text-slate-400 mb-1 block">No withholding on a payment under (supplier has a valid TIN)</label>
            <AmountInput className="input" value={settings.small_vendor_threshold} onChange={(v) => setSettings({ ...settings, small_vendor_threshold: v })} />
            <button className="btn-ghost text-xs mt-1" onClick={() => saveSettings({ small_vendor_threshold: stripCommas(settings.small_vendor_threshold) })}>Save</button>
          </div>
          <div>
            <label className="text-xs text-slate-400 mb-1 block">Rate multiplier when the supplier has no valid TIN</label>
            <input className="input" inputMode="decimal" min={1} max={3} aria-label="No-TIN rate multiplier"
              aria-invalid={!!noTinMultiplierError(settings.no_tin_multiplier) || undefined}
              value={settings.no_tin_multiplier} onChange={(e) => setSettings({ ...settings, no_tin_multiplier: e.target.value.replace(/[^0-9.]/g, '') })} />
            {noTinMultiplierError(settings.no_tin_multiplier) && (
              <p className="text-xs mt-1" role="alert" style={{ color: 'var(--ds-bad)' }}>{noTinMultiplierError(settings.no_tin_multiplier)}</p>
            )}
            <button className="btn-ghost text-xs mt-1 disabled:opacity-50" disabled={!!noTinMultiplierError(settings.no_tin_multiplier)}
              onClick={() => saveSettings({ no_tin_multiplier: settings.no_tin_multiplier })}>Save</button>
          </div>
          <div>
            <label className="text-xs text-slate-400 mb-1 block">Pay over by this day of the next month</label>
            <input className="input" inputMode="numeric" value={settings.remit_by_day} onChange={(e) => setSettings({ ...settings, remit_by_day: parseInt(e.target.value, 10) || 0 })} />
            <button className="btn-ghost text-xs mt-1" onClick={() => saveSettings({ remit_by_day: settings.remit_by_day })}>Save</button>
          </div>
        </div>
      )}

      {/* Deductions */}
      <div className="space-y-3">
        <h3 className="text-sm font-semibold text-white">Tax withheld from supplier payments</h3>
        {deductions.length === 0 ? (
          <p className="text-xs text-slate-500">Nothing withheld yet. Choose "Withhold tax" when you record a bill payment.</p>
        ) : (
          <div className="card overflow-x-auto">
            <table className="w-full text-sm">
              <thead><tr className="border-b border-surface-700">{['', 'Supplier', 'Bill', 'Without VAT', 'Rate', 'Tax kept', 'Pay over by', 'Credit note', ''].map((h, i) => <th key={i} className="px-3 py-3 text-left text-xs font-semibold text-slate-400 uppercase tracking-wider">{h}</th>)}</tr></thead>
              <tbody className="divide-y divide-surface-700">
                {deductions.map((d) => (
                  <tr key={d.id} className="table-row">
                    <td className="px-3 py-3">{d.status === 'withheld' && parseFloat(d.wht_amount) > 0 && <input type="checkbox" aria-label={`Pay over ${d.bill_number}`} className="accent-brand-500" checked={!!picked[d.id]} onChange={(e) => setPicked({ ...picked, [d.id]: e.target.checked })} />}</td>
                    <td className="px-3 py-3 text-white">{d.supplier_name}<span className="block text-[11px] text-slate-500">{d.supplier_tin ? `TIN ${d.supplier_tin}` : 'No TIN'}</span></td>
                    <td className="px-3 py-3 font-mono">{d.bill_number}</td>
                    <td className="px-3 py-3 font-mono">{formatCurrency(d.base_amount)}</td>
                    <td className="px-3 py-3 font-mono" title={d.rate_note}>{parseFloat(d.rate_percent)}%</td>
                    <td className="px-3 py-3 font-mono text-white">{formatCurrency(d.wht_amount)}</td>
                    <td className={`px-3 py-3 ${d.overdue ? 'text-red-400' : ''}`}>{d.status === 'remitted' ? `Paid (${d.remittance_reference})` : formatDate(d.due_date)}</td>
                    <td className="px-3 py-3 text-xs">{d.certificate_number || (parseFloat(d.wht_amount) > 0 ? <button className="btn-ghost text-xs" onClick={() => credit(d)}>Record</button> : '-')}</td>
                    <td className="px-3 py-3 text-[11px] text-slate-500">{d.rate_note}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {open.length > 0 && (
          <div className="card p-4 space-y-3" data-testid="wht-remit-box">
            <p className="text-sm text-white">Pay over to the tax authority: <span className="font-mono">{formatCurrency(pickedTotal)}</span> ({ids.length} ticked)</p>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <div><label className="text-xs text-slate-400 mb-1 block">Date paid</label><DateInput value={remit.remitted_on} onChange={(v) => setRemit({ ...remit, remitted_on: v })} /></div>
              <div><label className="text-xs text-slate-400 mb-1 block">Payment reference *</label><input className="input" aria-label="Payment reference" value={remit.reference} onChange={(e) => setRemit({ ...remit, reference: e.target.value })} /></div>
              <div><label className="text-xs text-slate-400 mb-1 block">Paid from</label>
                <select className="input" value={remit.method} onChange={(e) => setRemit({ ...remit, method: e.target.value })}><option value="bank_transfer">Bank</option><option value="cash">Cash</option></select></div>
            </div>
            <button className="btn-primary disabled:opacity-50" disabled={saving} onClick={payOver}>{saving ? <Loader2 size={16} className="animate-spin" /> : 'Record payment to the tax authority'}</button>
          </div>
        )}
      </div>

      {editing && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => setEditing(null)} />
          <div className="relative card w-full max-w-md p-6 space-y-4">
            <div className="flex items-center justify-between"><h2 className="text-lg font-bold text-white">{editing.id ? 'Edit rate' : 'Add a rate'}</h2><button aria-label="Close" onClick={() => setEditing(null)} className="text-slate-400 hover:text-white"><X size={20} /></button></div>
            <div><label className="text-xs text-slate-400 mb-1 block">Name</label><input className="input" value={editing.label ?? ''} onChange={(e) => setEditing({ ...editing, label: e.target.value })} /></div>
            <div><label className="text-xs text-slate-400 mb-1 block">Code (same code = same kind of payment)</label><input className="input font-mono" value={editing.payment_type ?? ''} disabled={!!editing.id} onChange={(e) => setEditing({ ...editing, payment_type: e.target.value })} /></div>
            <div className="grid grid-cols-2 gap-3">
              <div><label className="text-xs text-slate-400 mb-1 block">Company %</label><input className="input" inputMode="decimal" value={editing.company_rate ?? ''} onChange={(e) => setEditing({ ...editing, company_rate: e.target.value })} /></div>
              <div><label className="text-xs text-slate-400 mb-1 block">Individual %</label><input className="input" inputMode="decimal" value={editing.individual_rate ?? ''} onChange={(e) => setEditing({ ...editing, individual_rate: e.target.value })} /></div>
            </div>
            <div><label className="text-xs text-slate-400 mb-1 block">Starts on</label><DateInput value={editing.effective_from ?? today()} onChange={(v) => setEditing({ ...editing, effective_from: v })} /></div>
            <label className="flex items-center gap-2 text-xs text-slate-300"><input type="checkbox" className="accent-brand-500" checked={editing.is_active ?? true} onChange={(e) => setEditing({ ...editing, is_active: e.target.checked })} /> In use</label>
            <button className="btn-primary w-full justify-center disabled:opacity-50" disabled={saving} onClick={saveRate}>{saving ? <Loader2 size={16} className="animate-spin" /> : 'Save'}</button>
          </div>
        </div>
      )}
    </div>
  )
}
