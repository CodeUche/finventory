import { useEffect, useState } from 'react'
import { useIsMounted } from '@/hooks/useIsMounted'
import { confirmDialog } from '@/lib/dialog'
import { useDataRefresh } from '@/hooks/useDataRefresh'
import { Plus, X, Receipt, Loader2, Search, Trash2, Edit2, Folder, RefreshCw } from 'lucide-react'
import { Link, useSearchParams } from 'react-router-dom'
import SortSelect from '@/components/SortSelect'
import YearFilter, { yearToDateParams } from '@/components/YearFilter'
import MonthFilter, { monthToDateParams, type ArchiveMonth } from '@/components/MonthFilter'
import ExportButton from '@/components/ExportButton'
import toast from 'react-hot-toast'
import { billApi, supplierApi, taxApi, whtScheduleApi, bypassNextGets } from '@/services/api'
import { useModuleAccess } from '@/hooks/useModuleAccess'
import { NOT_CLAIMABLE_REASONS, NO_VAT_REASONS, supplierVatWarning } from '@/lib/purchaseTax'
import { formatCurrency, formatDate, normalizeAmountStr, stripCommas, apiErrorMessage } from '@/lib/utils'
import VatExcessReasonField, { isVatExcessRefusal, vatExcessReasonOk } from '@/components/VatExcessReasonField'
import { EXPENSE_CATEGORIES } from '@/lib/categories'
import AmountInput from '@/components/AmountInput'
import type { Bill } from '@/types'
import DateInput from '@/components/DateInput'
import { FieldTooltip } from '@/components/FieldTooltip'
import { usePagination } from '@/hooks/usePagination'
import Pagination from '@/components/Pagination'

interface Supplier { id: string; name: string; vat_registered?: 'yes' | 'no' | 'unknown'; tax_id?: string; tin_verified_on?: string | null; tin_format_ok?: boolean }
interface TaxClassOption { id: string; name: string; rate: string }
interface BillFolderOption { id: string; name: string }

const STATUS_BADGE: Record<string, string> = {
  draft: 'badge-slate',
  received: 'badge-yellow',
  approved: 'badge-orange',
  paid: 'badge-green',
  partially_paid: 'badge-blue',
  overdue: 'badge-red',
  voided: 'badge-slate',
}

// vat_claimable: '' = let Audity decide (from the supplier's VAT status), 'yes', or 'no' (not claimable: the VAT is added to this line's cost)
interface BillLineForm { description: string; quantity: string; unit_cost: string; category_label: string; capitalise: boolean; vat_claimable: '' | 'yes' | 'no'; vat_reason: string; vat_excess_reason?: string }
const BLANK_LINE: BillLineForm = { description: '', quantity: '1', unit_cost: '', category_label: '', capitalise: false, vat_claimable: '', vat_reason: '' }


interface BillForm {
  supplier: string
  customVendor: string
  folder: string
  reference: string
  issue_date: string
  due_date: string
  tax_percent: string
  tax_class_id: string
  notes: string
  status: string
  vat_treatment: string
  vat_not_claimable_reason: string
}

interface PayForm {
  wht_payment_type: string
  amount: string
  payment_date: string
  method: string
  reference: string
  notes: string
}

const today = new Date().toISOString().split('T')[0]
const inThirtyDays = new Date(Date.now() + 30 * 86400000).toISOString().split('T')[0]

const BLANK_BILL: BillForm = { supplier: '', customVendor: '', folder: '', reference: '', issue_date: today, due_date: inThirtyDays, tax_percent: '0', tax_class_id: '', notes: '', status: 'draft', vat_treatment: 'standard', vat_not_claimable_reason: '' }
const BLANK_PAY: PayForm = { wht_payment_type: '', amount: '', payment_date: today, method: 'cash', reference: '', notes: '' }

function agingBucket(dueDate: string): '0-30' | '31-60' | '61-90' | '90+' {
  const days = Math.floor((Date.now() - new Date(dueDate).getTime()) / 86400000)
  if (days <= 30) return '0-30'
  if (days <= 60) return '31-60'
  if (days <= 90) return '61-90'
  return '90+'
}

export default function BillsPage() {
  const mounted = useIsMounted()
  const [searchParams, setSearchParams] = useSearchParams()

  const [bills, setBills] = useState<Bill[]>([])
  const [suppliers, setSuppliers] = useState<Supplier[]>([])
  const [taxClasses, setTaxClasses] = useState<TaxClassOption[]>([])
  const [billFolders, setBillFolders] = useState<BillFolderOption[]>([])
  const [loading, setLoading] = useState(true)
  const [statusFilter, setStatusFilter] = useState('')
  const [search, setSearch] = useState('')
  const [sortBy, setSortBy] = useState('-created_at')
  const [archiveYear, setArchiveYear] = useState<number | null>(null)
  const [archiveMonth, setArchiveMonth] = useState<ArchiveMonth | null>(null)
  const activeDateParams = archiveMonth ? monthToDateParams(archiveMonth) : yearToDateParams(archiveYear)
  const handleYearChange = (y: number | null) => { setArchiveYear(y); if (y !== null) setArchiveMonth(null) }
  const handleMonthChange = (m: ArchiveMonth | null) => { setArchiveMonth(m); if (m !== null) setArchiveYear(null) }

  const [showModal, setShowModal] = useState(false)
  const [editingBillId, setEditingBillId] = useState<string | null>(null)
  // S4: a bill auto-created from a PO (on receipt, or via "Convert to Bill")
  // has its vendor, tax and line items DERIVED from that PO/receipt — freely
  // rewriting them here would desync the bill from what was actually
  // ordered/received, with nothing to reconcile back against. Set whenever
  // editing such a bill; drives which fields below get locked read-only.
  const [editingSourcePoNumber, setEditingSourcePoNumber] = useState<string | null>(null)
  const [form, setForm] = useState<BillForm>(BLANK_BILL)
  // Reviewer feedback: the New Bill modal read as cluttered/confusing — Folder,
  // Bill Status, and Reference are secondary to entering what's owed, so they're
  // tucked behind this toggle instead of always showing. Nothing is removed,
  // just not shown by default; editing an existing bill starts expanded since a
  // saved bill likely already has one of these set.
  const [showMoreOptions, setShowMoreOptions] = useState(false)
  const [lines, setLines] = useState<BillLineForm[]>([{ ...BLANK_LINE }])
  const [saving, setSaving] = useState(false)

  const [payBillId, setPayBillId] = useState<string | null>(null)
  const [payForm, setPayForm] = useState<PayForm>(BLANK_PAY)
  const [paying, setPaying] = useState(false)
  // Withholding tax on this payment (tax-module access needed to read the rate schedule).
  const taxAccess = useModuleAccess('tax')
  const [whtTypes, setWhtTypes] = useState<{ code: string; label: string }[]>([])
  const [whtPreview, setWhtPreview] = useState<null | { rate_percent: string; base_amount: string; wht_amount: string; net_paid: string; note: string; due_date: string }>(null)
  const [whtError, setWhtError] = useState('')
  useEffect(() => {
    if (!payBillId || !taxAccess.canView) return
    whtScheduleApi.paymentTypes().then((r) => setWhtTypes(r.data?.results ?? [])).catch(() => setWhtTypes([]))
  }, [payBillId, taxAccess.canView])
  useEffect(() => {
    setWhtPreview(null); setWhtError('')
    const amt = parseFloat(stripCommas(payForm.amount))
    if (!payBillId || !payForm.wht_payment_type || !(amt > 0)) return
    let cancelled = false
    billApi.whtPreview(payBillId, { amount: amt, payment_type: payForm.wht_payment_type, payment_date: payForm.payment_date })
      .then((r) => { if (!cancelled) setWhtPreview(r.data) })
      .catch((e) => { if (!cancelled) setWhtError(e?.response?.data?.error ?? 'Could not work out the withholding tax.') })
    return () => { cancelled = true }
  }, [payBillId, payForm.wht_payment_type, payForm.amount, payForm.payment_date])

  const load = async () => {
    setLoading(true)
    try {
      const params: Record<string, string> = { ...activeDateParams }
      if (statusFilter) params.status = statusFilter
      if (search) params.search = search
      if (sortBy) params.ordering = sortBy
      const [bRes, sRes, tRes, fRes] = await Promise.all([
        billApi.list({ ...params, page_size: 5000 }),
        supplierApi.list(),
        taxApi.classes(),
        billApi.folders(),
      ])
      setBills(bRes.data.results ?? bRes.data)
      setSuppliers(sRes.data.results ?? sRes.data)
      setTaxClasses(tRes.data.results ?? tRes.data)
      setBillFolders(fRes.data.results ?? fRes.data)
    } catch { { if (mounted.current) toast.error('Failed to load bills') } }
    finally { setLoading(false) }
  }

  useEffect(() => { load() }, [statusFilter, search, sortBy, archiveYear, archiveMonth])
  useDataRefresh(load)

  // Auto-open new bill modal when navigated from folder page with ?openNew=1&folder=<id>
  useEffect(() => {
    if (searchParams.get('openNew') === '1' && billFolders.length > 0) {
      const folderId = searchParams.get('folder') ?? ''
      setEditingBillId(null)
      setForm({ ...BLANK_BILL, folder: folderId })
      setLines([{ ...BLANK_LINE }])
      setShowMoreOptions(true)
      setShowModal(true)
      // Remove params from URL so modal doesn't re-open on refresh
      setSearchParams({}, { replace: true })
    }
  }, [searchParams, billFolders])

  // Compute line subtotal
  const lineSubtotal = lines.reduce((s, l) => {
    const qty = parseFloat(l.quantity) || 0
    const cost = parseFloat(stripCommas(l.unit_cost)) || 0
    return s + qty * cost
  }, 0)

  // Tax percent from selected class or manual entry
  const resolvedTaxPercent = parseFloat(form.tax_percent) || 0
  const vatWarning = supplierVatWarning(suppliers.find((x) => x.id === form.supplier), form.reference, resolvedTaxPercent > 0)
  const computedTaxAmount = lineSubtotal * resolvedTaxPercent / 100

  const handleTaxClassChange = (classId: string) => {
    const tc = taxClasses.find((t) => t.id === classId)
    setForm((f) => ({
      ...f,
      tax_class_id: classId,
      tax_percent: tc ? tc.rate : f.tax_percent,
    }))
  }

  const openCreate = () => {
    setEditingBillId(null)
    setEditingSourcePoNumber(null)
    setForm(BLANK_BILL)
    setLines([{ ...BLANK_LINE }])
    setShowMoreOptions(false)
    setNeedVatReason(false); setShowModal(true)
  }

  // Deep-link from Dashboard Quick Actions: /bills?new=1 opens the New Bill modal.
  useEffect(() => {
    if (searchParams.get('new') === '1') {
      openCreate()
      searchParams.delete('new')
      setSearchParams(searchParams, { replace: true })
    }
  }, [])

  const openEdit = (b: Bill) => {
    setEditingBillId(b.id)
    setEditingSourcePoNumber(b.source_po_number ?? null)
    const subtotal = parseFloat((b as any).subtotal ?? '0')
    const taxAmount = parseFloat(b.tax_amount ?? '0')
    const effectiveTaxPct = subtotal > 0 ? ((taxAmount / subtotal) * 100).toFixed(2) : '0'
    setForm({
      supplier: (b as any).supplier ?? '',
      customVendor: '',
      folder: (b as any).folder ?? '',
      reference: b.reference ?? '',
      issue_date: b.issue_date,
      due_date: b.due_date,
      tax_percent: effectiveTaxPct,
      tax_class_id: '',
      notes: (b as any).notes ?? '',
      status: b.status,
      vat_treatment: (b as any).vat_treatment ?? 'standard',
      vat_not_claimable_reason: (b as any).vat_not_claimable_reason ?? '',
    })
    const existingItems: typeof BLANK_LINE[] = ((b as any).items ?? []).map((item: any) => ({
      description: item.description ?? '',
      quantity: String(item.quantity ?? '1'),
      unit_cost: normalizeAmountStr(String(item.unit_cost ?? '')),
      category_label: item.expense_category_name ?? '',
      capitalise: Boolean(item.capitalise),
      vat_claimable: item.vat_claimable === true ? 'yes' : item.vat_claimable === false ? 'no' : '',
      vat_reason: item.vat_reason ?? '',
    }))
    setLines(existingItems.length > 0 ? existingItems : [{ ...BLANK_LINE }])
    setShowMoreOptions(true)
    setNeedVatReason(false); setShowModal(true)
  }

  // The VAT of one line: the bill's tax % on the line, none for lines with no VAT; plus the answer to "VAT claimable?".
  // Cents are kept as the server will round them; the server adds the lines up.
  const lineVatPayload = (l: BillLineForm) => {
    const out: Record<string, unknown> = {}
    if (resolvedTaxPercent > 0) {
      const net = (parseFloat(l.quantity) || 1) * (parseFloat(stripCommas(l.unit_cost)) || 0)
      out.vat_amount = NO_VAT_REASONS.includes(l.vat_reason) ? 0 : Math.round(net * resolvedTaxPercent) / 100
    }
    if (l.vat_excess_reason?.trim()) out.vat_excess_reason = l.vat_excess_reason.trim()
    if (l.vat_claimable === 'no') { out.vat_claimable = false; out.vat_reason = l.vat_reason || 'other' }
    else if (l.vat_claimable === 'yes') { out.vat_claimable = true }
    return out
  }

  // true after the server said a line's VAT is above the standard rate: each line then asks why
  const [needVatReason, setNeedVatReason] = useState(false)

  const handleSave = async () => {
    if (!form.supplier) { toast.error('Select a vendor'); return }
    if (form.supplier === 'other' && !form.customVendor.trim()) { toast.error('Enter vendor name'); return }
    if (lines.some((l) => !l.description || !l.unit_cost)) { toast.error('Fill all line items'); return }
    if (needVatReason && lines.some((l) => !vatExcessReasonOk(l.vat_excess_reason ?? ''))) {
      toast.error('Say why the VAT is higher than the standard rate (at least 5 characters)'); return
    }
    setSaving(true)
    try {
      const payload = {
        supplier: form.supplier !== 'other' ? form.supplier : null,
        vendor_name: form.supplier === 'other' ? form.customVendor.trim() : undefined,
        folder: form.folder || null,
        reference: form.reference,
        issue_date: form.issue_date,
        due_date: form.due_date,
        tax_amount: computedTaxAmount,
        notes: form.notes,
        status: form.status,
        vat_treatment: form.vat_treatment,
        vat_not_claimable_reason: form.vat_not_claimable_reason,
        items: lines.map((l) => ({
          description: l.description,
          quantity: parseFloat(l.quantity) || 1,
          unit_cost: parseFloat(stripCommas(l.unit_cost)) || 0,
          ...(l.category_label ? { category_label: l.category_label } : {}),
          ...(l.capitalise ? { capitalise: true } : {}),
          ...lineVatPayload(l),
        })),
      }
      if (editingBillId) {
        await billApi.update(editingBillId, payload)
        toast.success('Bill updated')
      } else {
        await billApi.create(payload)
        toast.success('Bill created')
      }
      setShowModal(false)
      setForm(BLANK_BILL)
      setLines([{ ...BLANK_LINE }])
      bypassNextGets()
      load()
    } catch (err: unknown) {
      const apiErr = (err as { response?: { data?: { error?: { message?: string } | string } } })?.response?.data?.error
      const msg = typeof apiErr === 'string' ? apiErr : (apiErr?.message ?? (editingBillId ? 'Failed to update bill' : 'Failed to create bill'))
      if (isVatExcessRefusal(msg)) setNeedVatReason(true)     // each line now asks why; the server's words stay in the toast
      toast.error(msg)
    }
    finally { setSaving(false) }
  }

  // After approve / void / pay the list is read past the cache: those calls end in an action name
  // (/bills/<id>/void/), so the cache never learns that the list itself changed, and the row kept
  // its old status for up to five minutes.
  const reloadFresh = () => { bypassNextGets(); load() }

  const handleApprove = async (id: string) => {
    try { await billApi.approve(id); toast.success('Bill approved'); reloadFresh() }
    catch (e) { toast.error(apiErrorMessage(e, 'Failed to approve bill')) }
  }

  const handleVoid = async (id: string) => {
    if (!(await confirmDialog('Void this bill?'))) return
    // The server says what the void did (and the date its entries were reversed on).
    try { const { data } = await billApi.void(id); toast.success(data?.message || 'Bill voided'); reloadFresh() }
    catch (e) { toast.error(apiErrorMessage(e, 'Failed to void bill')) }
  }

  const handlePay = async () => {
    if (!payBillId || !payForm.amount) { toast.error('Enter amount'); return }
    setPaying(true)
    try {
      const { wht_payment_type, ...rest } = payForm
      await billApi.pay(payBillId, { ...rest, amount: parseFloat(stripCommas(payForm.amount)), ...(wht_payment_type ? { wht_payment_type } : {}) })
      toast.success('Payment recorded')
      setPayBillId(null)
      setPayForm(BLANK_PAY)
      reloadFresh()
    } catch (err: unknown) {
      const apiErr = (err as { response?: { data?: { error?: { message?: string } | string } } })?.response?.data?.error
      toast.error(typeof apiErr === 'string' ? apiErr : (apiErr?.message ?? 'Failed to record payment'))
    }
    finally { setPaying(false) }
  }

  const updateLine = (i: number, field: keyof BillLineForm, value: string) => {
    setLines(lines.map((l, idx) => {
      if (idx !== i) return l
      const updated = { ...l, [field]: value }
      // Auto-fill description from category label when selected and description is empty
      if (field === 'category_label' && value && !l.description) {
        updated.description = value
      }
      return updated
    }))
  }

  const toggleCapitalise = (i: number) => {
    setLines(lines.map((l, idx) => (idx === i ? { ...l, capitalise: !l.capitalise } : l)))
  }

  // Summary
  const totalPayable = bills.filter((b) => b.status !== 'voided' && b.status !== 'paid').reduce((s, b) => s + parseFloat(b.amount_due), 0)
  const overdue = bills.filter((b) => b.status === 'overdue').reduce((s, b) => s + parseFloat(b.amount_due), 0)
  const now = new Date()
  const nextWeek = new Date(Date.now() + 7 * 86400000)
  const dueThisWeek = bills.filter((b) => {
    const d = new Date(b.due_date)
    return d >= now && d <= nextWeek && b.status !== 'paid' && b.status !== 'voided'
  }).reduce((s, b) => s + parseFloat(b.amount_due), 0)
  const paidThisMonth = bills.filter((b) => {
    const d = new Date(b.issue_date)
    return d.getMonth() === now.getMonth() && d.getFullYear() === now.getFullYear() && b.status === 'paid'
  }).reduce((s, b) => s + parseFloat(b.total_amount), 0)

  // AP Aging
  const unpaid = bills.filter((b) => b.status !== 'paid' && b.status !== 'voided' && b.status !== 'draft')
  const aging: Record<string, number> = { '0-30': 0, '31-60': 0, '61-90': 0, '90+': 0 }
  unpaid.forEach((b) => { aging[agingBucket(b.due_date)] += parseFloat(b.amount_due) })

  const summaryTiles = [
    { label: 'Total Payable', value: totalPayable, color: 'text-white', filter: '', hint: '' },
    { label: 'Overdue', value: overdue, color: 'text-red-400', filter: 'overdue', hint: 'Click to filter' },
    { label: 'Due This Week', value: dueThisWeek, color: 'text-red-400', filter: 'approved', hint: 'Click to filter' },
    { label: 'Paid This Month', value: paidThisMonth, color: 'text-emerald-400', filter: 'paid', hint: 'Click to filter' },
  ]
  const { page, setPage, pageSize, setPageSize, totalPages, paged, total } = usePagination(bills)

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">Bills</h1>
          <p className="text-slate-400 text-sm">({total}) Total Bills</p>
        </div>
        <div className="flex items-center gap-2 sm:ml-auto">
          <button onClick={() => { bypassNextGets(); load() }} disabled={loading} className="btn-ghost p-2 text-slate-400 hover:text-white" title="Refresh">
            <RefreshCw size={16} className={loading ? 'animate-spin' : ''} />
          </button>
          <Link to="/bills/folders" className="btn-secondary flex items-center gap-2">
            <Folder size={15} /> Folders
          </Link>
          <button className="btn-primary" onClick={openCreate}>
            <Plus size={16} /> New Bill
          </button>
        </div>
      </div>

      {/* Summary cards — clickable to filter */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
        {summaryTiles.map((t) => (
          <button
            key={t.label}
            onClick={() => t.filter ? setStatusFilter(statusFilter === t.filter ? '' : t.filter) : undefined}
            data-clickable={t.filter ? 'true' : 'false'}
            data-active={statusFilter === t.filter && t.filter ? 'true' : 'false'}
            className="ds-proc-tile"
          >
            <p className="ds-proc-tile-label">{t.label}</p>
            <p className={`ds-proc-tile-value ${t.color}`}>{formatCurrency(t.value)}</p>
            {t.hint && <p className="ds-proc-tile-hint">{t.hint}</p>}
          </button>
        ))}
      </div>

      {/* Filters */}
      <div className="flex flex-col sm:flex-row sm:flex-wrap sm:items-center gap-3">
        <div className="ds-proc-search relative flex-1 min-w-[240px] max-w-xs">
          <Search size={16} className="absolute left-3.5 top-1/2 -translate-y-1/2 text-slate-500" />
          <input className="input pl-9" aria-label="Search bills" placeholder="Search bill number or supplier…" value={search} onChange={(e) => setSearch(e.target.value)} />
        </div>
        <SortSelect
          value={sortBy}
          onChange={setSortBy}
          options={[
            { label: 'Newest first', value: '-created_at' },
            { label: 'Oldest first', value: 'created_at' },
            { label: 'Amount ↓', value: '-total_amount' },
            { label: 'Amount ↑', value: 'total_amount' },
            { label: 'Due date ↑', value: 'due_date' },
          ]}
        />
        <select className="input max-w-xs" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
          <option value="">All Statuses</option>
          {['draft', 'received', 'approved', 'paid', 'partially_paid', 'overdue', 'voided'].map((s) => (
            <option key={s} value={s}>{s.replace('_', ' ')}</option>
          ))}
        </select>
        {statusFilter && (
          <button onClick={() => setStatusFilter('')} className="btn-ghost text-sm px-3">
            <X size={14} /> Clear
          </button>
        )}
        <YearFilter selectedYear={archiveYear} onChange={handleYearChange} />
        <MonthFilter selectedMonth={archiveMonth} onChange={handleMonthChange} />
        <ExportButton endpoint="/bills/" filename="bills" params={activeDateParams} />
      </div>

      {/* Table */}
      <div className="card p-0 overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-surface-700">
                {['Bill #', 'Supplier', 'Ref', 'Issue Date', 'Due Date', 'Total', 'Paid', 'Due', 'Status', 'Actions'].map((h) => (
                  // Ref and Issue Date drop out on narrower screens so Status and Actions stay in view.
                  <th key={h} className={`${h === 'Ref' || h === 'Issue Date' ? 'hidden xl:table-cell ' : ''}px-4 py-3.5 text-left text-xs font-semibold text-slate-400 uppercase tracking-wider`}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {loading ? (
                Array.from({ length: 5 }).map((_, i) => (
                  <tr key={i} className="table-row">
                    {Array.from({ length: 10 }).map((_, j) => (
                      <td key={j} className="px-4 py-3.5"><div className="h-4 bg-surface-700 rounded animate-pulse w-16" /></td>
                    ))}
                  </tr>
                ))
              ) : total === 0 ? (
                <tr>
                  <td colSpan={10} className="p-4">
                    <div className="ds-empty">
                      <Receipt size={32} aria-hidden="true" />
                      <p>No Bills Found</p>
                    </div>
                  </td>
                </tr>
              ) : paged.map((b) => (
                <tr key={b.id} className="table-row">
                  <td className="px-4 py-3.5 font-mono text-brand-400 whitespace-nowrap">{b.bill_number}</td>
                  <td className="px-4 py-3.5 text-slate-300">
                    {b.supplier_name}
                    {(b as any).folder_name && (
                      <p className="text-xs text-slate-500 flex items-center gap-1 mt-0.5">
                        <Folder size={10} />{(b as any).folder_name}
                      </p>
                    )}
                  </td>
                  <td className="hidden xl:table-cell px-4 py-3.5 text-slate-400">
                    {b.reference || '—'}
                    {b.source_po_number && (
                      <p className="text-[10px] text-brand-400 mt-0.5" title="Auto-created from this Purchase Order — a reliable link, unlike Reference which is free text">
                        Linked PO: {b.source_po_number}
                      </p>
                    )}
                  </td>
                  <td className="hidden xl:table-cell px-4 py-3.5 text-slate-400">{formatDate(b.issue_date)}</td>
                  <td className="px-4 py-3.5 text-slate-400">{formatDate(b.due_date)}</td>
                  <td className="px-4 py-3.5 text-white font-semibold">{formatCurrency(b.total_amount)}</td>
                  <td className="px-4 py-3.5 text-emerald-400">{formatCurrency(b.amount_paid)}</td>
                  <td className="px-4 py-3.5 text-red-400">{formatCurrency(b.amount_due)}</td>
                  <td className="px-4 py-3.5"><span className={`${STATUS_BADGE[b.status] ?? 'badge-slate'} whitespace-nowrap`}>{b.status.replace('_', ' ')}</span></td>
                  <td className="px-4 py-3.5">
                    <div className="flex items-center gap-1.5">
                      {(b.status === 'draft' || b.status === 'received') && (
                        <button onClick={() => openEdit(b)} className="p-1 text-slate-500 hover:text-white transition-colors" title="Edit bill">
                          <Edit2 size={13} />
                        </button>
                      )}
                      {b.status === 'received' && (
                        <button onClick={() => handleApprove(b.id)} className="text-xs px-2.5 py-1 rounded-lg bg-brand-500/15 text-brand-400 hover:bg-brand-500/25 transition-colors">Approve</button>
                      )}
                      {(b.status === 'approved' || b.status === 'partially_paid' || b.status === 'overdue') && (
                        <button onClick={() => { setPayBillId(b.id); setPayForm({ ...BLANK_PAY, amount: normalizeAmountStr(b.amount_due) }) }} className="text-xs px-2.5 py-1 rounded-lg bg-emerald-500/15 text-emerald-400 hover:bg-emerald-500/25 transition-colors">Pay</button>
                      )}
                      {b.status !== 'voided' && b.status !== 'paid' && (
                        <button onClick={() => handleVoid(b.id)} className="p-1 text-red-400 hover:opacity-80 transition-opacity" title="Void bill" aria-label="Void bill"><Trash2 size={13} /></button>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <Pagination page={page} totalPages={totalPages} pageSize={pageSize} total={total}
          onPage={setPage} onPageSize={setPageSize} />
      </div>

      {/* AP Aging */}
      <div className="ds-proc-panel">
        <h3>AP Aging Analysis</h3>
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
          {(['0-30', '31-60', '61-90', '90+'] as const).map((bucket, i) => (
            <div key={bucket} className="ds-proc-tile">
              <p className="ds-proc-tile-label">{bucket} days</p>
              <p className={`ds-proc-tile-value ${i === 0 ? 'text-emerald-400' : 'text-red-400'}`}>
                {formatCurrency(aging[bucket])}
              </p>
            </div>
          ))}
        </div>
      </div>

      {/* New / Edit Bill Modal */}
      {showModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => setShowModal(false)} />
          <div className="relative card w-full max-w-2xl p-6 space-y-5 overflow-y-auto max-h-[90vh]">
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-bold text-white">{editingBillId ? 'Edit Bill' : 'New Bill'}</h2>
              <button onClick={() => setShowModal(false)} className="text-slate-400 hover:text-white"><X size={20} /></button>
            </div>
            {editingSourcePoNumber && (
              <div className="rounded-lg border border-brand-500/30 bg-brand-500/10 px-3 py-2 text-xs text-brand-300">
                This bill was created from Purchase Order <span className="font-mono font-semibold">{editingSourcePoNumber}</span>.
                Vendor, tax and line items come from the PO/receipt and are locked here to keep the two in sync — process a
                Purchase Return on the PO if the quantities or amounts were wrong. Due date, folder, status and notes are
                still yours to change.
              </div>
            )}
            <div className="grid grid-cols-2 gap-4">
              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Vendor *<FieldTooltip text="The supplier or company who sent you this bill. Select from your suppliers list, or enter a custom name." /></label>
                <select
                  className="input disabled:opacity-60 disabled:cursor-not-allowed"
                  value={form.supplier}
                  disabled={!!editingSourcePoNumber}
                  onChange={(e) => setForm({ ...form, supplier: e.target.value, customVendor: '' })}
                >
                  <option value="">— Select Vendor —</option>
                  <option value="other">Other / Custom Vendor</option>
                  {suppliers.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
                </select>
                {form.supplier === 'other' && !editingSourcePoNumber && (
                  <input
                    className="input mt-2"
                    placeholder="Enter vendor / supplier name"
                    value={form.customVendor}
                    onChange={(e) => setForm({ ...form, customVendor: e.target.value })}
                    autoFocus
                  />
                )}
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Issue Date<FieldTooltip text="The date printed on the supplier's invoice — when they say they raised the bill." /></label>
                <DateInput value={form.issue_date} onChange={(v) => setForm({ ...form, issue_date: v })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Due Date<FieldTooltip text="The deadline by which you must pay this bill. The app will flag overdue bills automatically." /></label>
                <DateInput value={form.due_date} onChange={(v) => setForm({ ...form, due_date: v })} />
              </div>

              {/* Smart Tax Field */}
              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Tax Class or Rate %<FieldTooltip text="The VAT or tax charged by the supplier. Select a tax class or enter a percentage manually — e.g. 7.5 for 7.5% VAT." /></label>
                <div className="flex gap-2">
                  <select
                    className="input flex-1 text-sm disabled:opacity-60 disabled:cursor-not-allowed"
                    value={form.tax_class_id}
                    disabled={!!editingSourcePoNumber}
                    onChange={(e) => handleTaxClassChange(e.target.value)}
                  >
                    <option value="">— Tax Class —</option>
                    {taxClasses.map((t) => (
                      <option key={t.id} value={t.id}>{t.name} ({parseFloat(t.rate).toFixed(1)}%)</option>
                    ))}
                  </select>
                  <div className="relative w-24 shrink-0">
                    <input
                      type="text" inputMode="decimal" className="input pr-6 text-sm disabled:opacity-60 disabled:cursor-not-allowed" placeholder="0"
                      value={form.tax_percent}
                      disabled={!!editingSourcePoNumber}
                      onChange={(e) => setForm({ ...form, tax_percent: e.target.value, tax_class_id: '' })}
                    />
                    <span className="absolute right-3 top-1/2 -translate-y-1/2 text-slate-500 text-xs">%</span>
                  </div>
                </div>
              </div>
            </div>

            {/* VAT treatment: applies to the whole bill */}
            <div className="grid grid-cols-2 gap-4">
              <div>
                <label className="text-xs text-slate-400 mb-1 block">VAT treatment<FieldTooltip text="Exempt purchases carry VAT that cannot be claimed back." /></label>
                <select className="input" value={form.vat_treatment} onChange={(e) => setForm({ ...form, vat_treatment: e.target.value })}>
                  <option value="standard">Standard rate</option>
                  <option value="zero_rated">Zero-rated</option>
                  <option value="exempt">Exempt</option>
                </select>
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">VAT cannot be claimed back?<FieldTooltip text="Choose a reason if the VAT on this bill can never be claimed back, for example private use." /></label>
                <select className="input" value={form.vat_not_claimable_reason} onChange={(e) => setForm({ ...form, vat_not_claimable_reason: e.target.value })}>
                  <option value="">No, claimable if the other rules are met</option>
                  <option value="private_use">Private or non-business use</option>
                  <option value="entertainment">Entertainment and hospitality</option>
                  <option value="motor_vehicle">Passenger motor vehicles</option>
                  <option value="other">Other</option>
                </select>
              </div>
              <p className="col-span-2 text-[11px] text-slate-500 -mt-2">Each line below has its own "VAT claimable?" answer. VAT that cannot be claimed is added to the cost of that line.</p>
              {vatWarning && (
                <p className="col-span-2 text-xs text-amber-400 border border-amber-500/30 rounded-lg p-2" data-testid="supplier-vat-warning">{vatWarning}</p>
              )}
            </div>

            {/* Secondary fields — Reference/Folder/Status are metadata, not what's
                owed, so they stay tucked away unless the user asks for them
                (reviewer feedback: the full form read as cluttered). */}
            <div>
              <button
                type="button"
                onClick={() => setShowMoreOptions((v) => !v)}
                className="text-xs text-slate-400 hover:text-white transition-colors flex items-center gap-1"
              >
                {showMoreOptions ? '− Hide' : '+ More'} options (Reference, Folder, Status)
              </button>
              {showMoreOptions && (
                <div className="grid grid-cols-2 gap-4 mt-3">
                  <div>
                    <label className="text-xs text-slate-400 mb-1 block">Reference<FieldTooltip text="The invoice number printed on the supplier's document. Write it here to match your records to theirs — useful if there's ever a dispute." /></label>
                    <input className="input" placeholder="Invoice/PO ref" value={form.reference} onChange={(e) => setForm({ ...form, reference: e.target.value })} />
                  </div>
                  <div>
                    <label className="text-xs text-slate-400 mb-1 block">Folder (optional)<FieldTooltip text="Organise bills into folders for easier management — e.g. 'Utilities', 'Rent', 'Suppliers'." /></label>
                    <select className="input" value={form.folder} onChange={(e) => setForm({ ...form, folder: e.target.value })}>
                      <option value="">— No folder —</option>
                      {billFolders.map((f) => <option key={f.id} value={f.id}>{f.name}</option>)}
                    </select>
                  </div>
                  <div>
                    <label className="text-xs text-slate-400 mb-1 block">Bill Status<FieldTooltip text="Draft = you haven't received the physical bill yet. Received = bill is in hand. Approved = authorised for payment." /></label>
                    <select className="input" value={form.status} onChange={(e) => setForm({ ...form, status: e.target.value })}>
                      <option value="draft">Draft</option>
                      <option value="received">Received</option>
                      <option value="approved">Approved</option>
                    </select>
                  </div>
                </div>
              )}
            </div>

            {/* Line Items */}
            <div>
              <p className="text-xs font-semibold text-slate-400 uppercase tracking-wider mb-2">Line Items</p>
              {/* Column headers */}
              <div className="grid grid-cols-12 gap-2 px-3 mb-1">
                <div className="col-span-5 text-xs text-slate-500 flex items-center gap-1">Category <FieldTooltip text="What type of expense this bill is for — e.g. Rent, Utilities, Supplies. Used in reports." /></div>
                <div className="col-span-2 text-xs text-slate-500">Qty</div>
                <div className="col-span-4 text-xs text-slate-500 flex items-center gap-1">Unit Cost <FieldTooltip text="The total amount before tax on this bill line. Multiply by quantity to get the line subtotal." /></div>
              </div>
              <div className="space-y-3">
                {lines.map((line, i) => (
                  <div key={i} className="bg-surface-900/40 rounded-xl p-3 space-y-2">
                    <div className="grid grid-cols-12 gap-2 items-center">
                      <div className="col-span-5">
                        <select
                          className="input py-1.5 text-sm disabled:opacity-60 disabled:cursor-not-allowed"
                          value={line.category_label}
                          disabled={!!editingSourcePoNumber}
                          onChange={(e) => updateLine(i, 'category_label', e.target.value)}
                        >
                          <option value="">— Category (optional) —</option>
                          {EXPENSE_CATEGORIES.map((c) => <option key={c} value={c}>{c}</option>)}
                        </select>
                      </div>
                      <div className="col-span-2">
                        <input type="number" min="1" className="input py-1.5 text-sm disabled:opacity-60 disabled:cursor-not-allowed" placeholder="Qty" value={line.quantity} disabled={!!editingSourcePoNumber} onChange={(e) => updateLine(i, 'quantity', e.target.value)} />
                      </div>
                      <div className="col-span-4">
                        <AmountInput className="input py-1.5 text-sm disabled:opacity-60 disabled:cursor-not-allowed" placeholder="Unit Cost" value={line.unit_cost} disabled={!!editingSourcePoNumber} onChange={(v) => updateLine(i, 'unit_cost', v)} />
                      </div>
                      {!editingSourcePoNumber && (
                        <div className="col-span-1 flex justify-center">
                          <button onClick={() => setLines(lines.filter((_, idx) => idx !== i))} className="p-1 text-slate-500 hover:text-red-400 transition-colors"><Trash2 size={14} /></button>
                        </div>
                      )}
                    </div>
                    <div className="text-xs text-slate-500 flex items-center gap-1 px-0.5 -mb-1">Description <FieldTooltip text="A short note about what this bill line is for. Helps you identify it later." /></div>
                    <input
                      className="input py-1.5 text-sm disabled:opacity-60 disabled:cursor-not-allowed"
                      placeholder="Description"
                      value={line.description}
                      disabled={!!editingSourcePoNumber}
                      onChange={(e) => updateLine(i, 'description', e.target.value)}
                    />
                    {resolvedTaxPercent > 0 && (
                      <div className="grid grid-cols-2 gap-2 mt-1.5" data-testid={`vat-line-${i}`}>
                        <div>
                          <label className="text-[11px] text-slate-500 block">VAT claimable?<FieldTooltip text="Leave on 'Let Audity decide' to follow the supplier's VAT status. Choose No if the VAT can never be claimed back: it is then added to the cost of this line." /></label>
                          <select className="input py-1 text-sm" value={line.vat_claimable}
                            onChange={(e) => setLines(lines.map((l, idx) => idx === i ? { ...l, vat_claimable: e.target.value as BillLineForm['vat_claimable'], vat_reason: e.target.value === 'no' ? (l.vat_reason || 'private_use') : '' } : l))}>
                            <option value="">Let Audity decide</option>
                            <option value="yes">Yes</option>
                            <option value="no">No, add it to the cost</option>
                          </select>
                        </div>
                        {line.vat_claimable === 'no' && (
                          <div>
                            <label className="text-[11px] text-slate-500 block">Why not?</label>
                            <select className="input py-1 text-sm" value={line.vat_reason} onChange={(e) => updateLine(i, 'vat_reason', e.target.value)}>
                              {NOT_CLAIMABLE_REASONS.map((r) => <option key={r.value} value={r.value}>{r.label}</option>)}
                            </select>
                          </div>
                        )}
                      </div>
                    )}
                    {needVatReason && resolvedTaxPercent > 0 && (
                      <VatExcessReasonField className="mt-1.5" id={`bill-vat-why-${i}`} value={line.vat_excess_reason ?? ''}
                        onChange={(v) => updateLine(i, 'vat_excess_reason', v)} />
                    )}
                    <label className="mt-1.5 flex items-center gap-2 text-xs text-slate-400 cursor-pointer select-none">
                      <input type="checkbox" className="accent-brand-500" checked={line.capitalise} disabled={!!editingSourcePoNumber} onChange={() => toggleCapitalise(i)} />
                      Capitalise as fixed asset
                      <FieldTooltip text="Books this line to Fixed Assets (1500) instead of an expense and creates an asset record on approval." />
                    </label>
                  </div>
                ))}
              </div>
              {!editingSourcePoNumber && (
                <button onClick={() => setLines([...lines, { ...BLANK_LINE }])} className="btn-ghost text-sm mt-2 flex items-center gap-1">
                  <Plus size={13} /> Add Line
                </button>
              )}
            </div>

            {/* Totals summary */}
            {lineSubtotal > 0 && (
              <div className="text-sm space-y-1 border-t border-surface-700 pt-3">
                <div className="flex justify-between text-slate-400">
                  <span>Subtotal</span><span className="font-mono">{formatCurrency(lineSubtotal)}</span>
                </div>
                {resolvedTaxPercent > 0 && (
                  <div className="flex justify-between text-slate-400">
                    <span>Tax ({resolvedTaxPercent}%)</span><span className="font-mono">{formatCurrency(computedTaxAmount)}</span>
                  </div>
                )}
                <div className="flex justify-between text-white font-semibold border-t border-surface-700 pt-1">
                  <span>Total</span><span className="font-mono">{formatCurrency(lineSubtotal + computedTaxAmount)}</span>
                </div>
              </div>
            )}

            <div>
              <label className="text-xs text-slate-400 mb-1 block">Notes<FieldTooltip text="Any extra details about this bill — e.g. payment instructions, delivery terms, or dispute notes." /></label>
              <textarea className="input resize-none" rows={2} value={form.notes} onChange={(e) => setForm({ ...form, notes: e.target.value })} />
            </div>

            <div className="flex gap-3 pt-1">
              <button className="flex-1 py-2.5 rounded-xl border border-surface-600 text-slate-400 hover:text-white hover:border-surface-500 transition-colors text-sm" onClick={() => setShowModal(false)}>Cancel</button>
              <button className="btn-primary flex-1 py-2.5 justify-center disabled:opacity-50" onClick={handleSave} disabled={saving}>
                {saving ? <Loader2 size={16} className="animate-spin" /> : (editingBillId ? 'Update Bill' : 'Create Bill')}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Record Payment Modal */}
      {payBillId && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => setPayBillId(null)} />
          <div className="relative card w-full max-w-md p-6 space-y-5">
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-bold text-white">Record Payment</h2>
              <button onClick={() => setPayBillId(null)} className="text-slate-400 hover:text-white"><X size={20} /></button>
            </div>
            <div className="grid grid-cols-2 gap-4">
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Amount *</label>
                <AmountInput className="input" value={payForm.amount} onChange={(v) => setPayForm({ ...payForm, amount: v })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Date</label>
                <DateInput value={payForm.payment_date} onChange={(v) => setPayForm({ ...payForm, payment_date: v })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Method</label>
                <select className="input" value={payForm.method} onChange={(e) => setPayForm({ ...payForm, method: e.target.value })}>
                  {[{ v: 'cash', l: 'Cash' }, { v: 'bank_transfer', l: 'Bank Transfer' }, { v: 'cheque', l: 'Cheque' }, { v: 'pos', l: 'POS' }].map(({ v, l }) => <option key={v} value={v}>{l}</option>)}
                </select>
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Reference</label>
                <input className="input" value={payForm.reference} onChange={(e) => setPayForm({ ...payForm, reference: e.target.value })} />
              </div>
              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Notes</label>
                <input className="input" value={payForm.notes} onChange={(e) => setPayForm({ ...payForm, notes: e.target.value })} />
              </div>
              {whtTypes.length > 0 && (
                <div className="col-span-2 rounded-xl border border-surface-700 p-3 space-y-2" data-testid="wht-box">
                  <label className="text-xs text-slate-400 block">Withhold tax from this supplier?<FieldTooltip text="You keep part of the payment and pay it to the tax authority by the 21st of next month. The rate comes from your rate schedule in Tax, and VAT is not part of what the rate is applied to." /></label>
                  <select className="input" value={payForm.wht_payment_type} onChange={(e) => setPayForm({ ...payForm, wht_payment_type: e.target.value })}>
                    <option value="">No withholding</option>
                    {whtTypes.map((t) => <option key={t.code} value={t.code}>{t.label}</option>)}
                  </select>
                  {whtError && <p className="text-xs text-red-400">{whtError}</p>}
                  {whtPreview && (
                    <div className="text-xs text-slate-300 space-y-0.5" data-testid="wht-preview">
                      <div className="flex justify-between"><span>Amount the rate applies to (without VAT)</span><span className="font-mono">{formatCurrency(whtPreview.base_amount)}</span></div>
                      <div className="flex justify-between"><span>Rate</span><span className="font-mono">{parseFloat(whtPreview.rate_percent)}%</span></div>
                      <div className="flex justify-between"><span>Tax you keep and pay over by {formatDate(whtPreview.due_date)}</span><span className="font-mono">{formatCurrency(whtPreview.wht_amount)}</span></div>
                      <div className="flex justify-between font-semibold text-white"><span>Cash that leaves the bank</span><span className="font-mono">{formatCurrency(whtPreview.net_paid)}</span></div>
                      {whtPreview.note && <p className="text-amber-400">{whtPreview.note}</p>}
                    </div>
                  )}
                </div>
              )}
            </div>
            <div className="flex gap-3 pt-1">
              <button className="flex-1 py-2.5 rounded-xl border border-surface-600 text-slate-400 hover:text-white hover:border-surface-500 transition-colors text-sm" onClick={() => setPayBillId(null)}>Cancel</button>
              <button className="btn-primary flex-1 py-2.5 justify-center disabled:opacity-50" onClick={handlePay} disabled={paying}>
                {paying ? <Loader2 size={16} className="animate-spin" /> : 'Record Payment'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
