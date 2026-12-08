import { isCustomerStatement } from '@/lib/statementShape'
import { useEffect, useState } from 'react'
import { DS_CHART } from '@/lib/chartTheme'
import { confirmDialog } from '@/lib/dialog'
import { useSearchParams } from 'react-router-dom'
import { useDataRefresh } from '@/hooks/useDataRefresh'
import { Plus, Search, Users, X, Pencil, Loader2, FileText, RefreshCw, Download, Trash2, MinusCircle, ChevronRight, Maximize2, Minimize2, Scale } from 'lucide-react'
import toast from 'react-hot-toast'
import { customerApi, bypassNextGets } from '@/services/api'
import ExportButton from '@/components/ExportButton'
import SortSelect from '@/components/SortSelect'
import { formatCurrency, formatDate, getStatusColor, stripCommas, normalizeAmountStr } from '@/lib/utils'
import { deliveryFigures } from '@/lib/saleMath'
import AmountInput from '@/components/AmountInput'
import DateInput from '@/components/DateInput'
import { FieldTooltip } from '@/components/FieldTooltip'
import GLAccountSelect from '@/components/GLAccountSelect'
import AdjustOpeningBalanceModal from '@/components/AdjustOpeningBalanceModal'
import StoreCreditPanel from '@/components/StoreCreditPanel'
import StatementStoreCredit from '@/components/StatementStoreCredit'
import { useModuleAccess } from '@/hooks/useModuleAccess'
import { useAuthStore } from '@/store/authStore'
import { saveBlobFile } from '@/lib/saveBlobFile'
import type { Customer } from '@/types'

function creditScoreColor(score: number) {
  if (score <= 30) return { text: 'text-red-400', ring: DS_CHART.bad, label: 'Poor' }
  if (score <= 50) return { text: 'text-red-400', ring: '#FF6669', label: 'Fair' }
  if (score <= 70) return { text: 'text-amber-400', ring: '#FECB01', label: 'Avg' }
  if (score <= 85) return { text: 'text-emerald-300', ring: '#6ee7b7', label: 'Good' }
  return { text: 'text-emerald-400', ring: DS_CHART.good, label: 'Excellent' }
}

function CreditScoreWheel({ score, size = 36 }: { score?: number; size?: number }) {
  if (score == null) return <span className="text-slate-600 text-xs">—</span>
  const c = creditScoreColor(score)
  const r = (size / 2) - 3
  const circ = 2 * Math.PI * r
  const dash = (score / 100) * circ
  return (
    <div className="relative inline-flex items-center justify-center" style={{ width: size, height: size }}>
      <svg viewBox={`0 0 ${size} ${size}`} width={size} height={size} style={{ transform: 'rotate(-90deg)' }}>
        <circle cx={size / 2} cy={size / 2} r={r} fill="none" stroke="#334155" strokeWidth="3" />
        <circle cx={size / 2} cy={size / 2} r={r} fill="none" strokeWidth="3"
          strokeDasharray={`${dash} ${circ}`} stroke={c.ring} strokeLinecap="round" />
      </svg>
      <span className={`absolute text-[8px] font-bold ${c.text}`}>{score}</span>
    </div>
  )
}

const CUSTOMER_TYPES = [
  'retail',        // Walk-in / general customer
  'wholesale',     // Bulk buyer, periodic orders
  'distributor',   // Resells to third parties
  'corporate',     // Business/company account
  'client',        // Professional service client
  'passenger',     // Transport / hospitality
  'vip',           // Premium / priority customer
  'government',    // Government / public sector
  'ngo',           // Non-profit / NGO
]

interface NewCustomerForm {
  name: string
  customer_type: string
  email: string
  phone: string
  address: string
  credit_limit: string
  receivable_account: string
}

const BLANK: NewCustomerForm = {
  name: '',
  customer_type: 'retail',
  email: '',
  phone: '',
  address: '',
  credit_limit: '0',
  receivable_account: '',
}

// A blank GL override means "use the organisation default" — send null, not "".
// credit_limit is held comma-formatted for display (AmountInput) — strip before
// sending or the DecimalField rejects it ("A valid number is required"). An
// empty string is equally invalid: AmountInput blanks a zero field on focus, so
// clicking in and tabbing out with no input leaves "" — send 0, the field default.
const toPayload = (f: NewCustomerForm) => ({
  ...f,
  receivable_account: f.receivable_account || null,
  credit_limit: stripCommas(f.credit_limit).trim() || '0',
})

export default function CustomersPage() {
  const { organisation, memberRole, user: authUser } = useAuthStore()
  const { canWrite: canWriteCustomersTick } = useModuleAccess('customers')
  const isManagerOrAbove = memberRole === 'owner' || memberRole === 'admin' || memberRole === 'manager' || authUser?.is_superuser === true
  const canWriteCustomers = canWriteCustomersTick || memberRole === 'owner' || memberRole === 'admin' || authUser?.is_superuser === true
  const [customers, setCustomers] = useState<Customer[]>([])
  const [loading, setLoading] = useState(true)
  const [search, setSearch] = useState('')
  const [typeFilter, setTypeFilter] = useState('')
  const [sortBy, setSortBy] = useState('name')
  const [outstandingOnly, setOutstandingOnly] = useState(false)

  const [showModal, setShowModal] = useState(false)
  const [form, setForm] = useState<NewCustomerForm>(BLANK)
  const [saving, setSaving] = useState(false)

  // Opening balance — only captured at creation time; adjusting it later goes
  // through the dedicated "Adjust Opening Balance" action (GL-safe).
  const [obAmount, setObAmount] = useState('')
  const [obDate, setObDate] = useState(() => new Date().toISOString().split('T')[0])
  const [balanceParty, setBalanceParty] = useState<Customer | null>(null)

  const [selected, setSelected] = useState<Customer | null>(null)
  const [showEditModal, setShowEditModal] = useState(false)
  const [editId, setEditId] = useState<string | null>(null)
  const [editForm, setEditForm] = useState<NewCustomerForm>(BLANK)

  // Statement
  const [showStatement, setShowStatement] = useState(false)
  const [statementData, setStatementData] = useState<any>(null)
  const [stmtError, setStmtError] = useState(false)
  const [stmtFrom, setStmtFrom] = useState(() => {
    const d = new Date(); d.setDate(1); return d.toISOString().split('T')[0]
  })
  const [stmtTo, setStmtTo] = useState(() => new Date().toISOString().split('T')[0])
  const [loadingStmt, setLoadingStmt] = useState(false)
const [stmtMaximized, setStmtMaximized] = useState(false)

  // Debit modal
  const [showDebitModal, setShowDebitModal] = useState(false)
  const [debitForm, setDebitForm] = useState({ amount: '', reference: '', description: '', debit_date: new Date().toISOString().split('T')[0] })
  const [savingDebit, setSavingDebit] = useState(false)

  const load = async (silent = false) => {
    if (!silent) setLoading(true)
    try {
      const { data } = await customerApi.list({
        search,
        customer_type: typeFilter || undefined,
        ordering: sortBy,
        has_outstanding: outstandingOnly || undefined,
      })
      setCustomers(data.results ?? data)
    } catch (err: any) {
      // Silent background refreshes must not toast; network blips shouldn't
      // spam either — only real HTTP errors surface (deduped by id).
      if (!silent && err?.response) toast.error('Failed to load customers', { id: 'cust-load-err' })
    }
    finally { if (!silent) setLoading(false) }
  }

  useEffect(() => { load() }, [search, typeFilter, sortBy, outstandingOnly])
  // Background auto-refresh must be SILENT — repeated 'audity:data-changed'
  // events (offline sync retries, connectivity flaps) otherwise strobe the
  // table between skeleton and content so the list "never displays".
  useDataRefresh(() => load(true))

  // Deep-link from Dashboard Quick Actions: /customers?new=1 opens the New Customer modal.
  const [searchParams, setSearchParams] = useSearchParams()
  useEffect(() => {
    if (searchParams.get('new') === '1') {
      setShowModal(true)
      searchParams.delete('new')
      setSearchParams(searchParams, { replace: true })
    }
  }, [])

  const handleCreate = async () => {
    if (!form.name.trim()) { toast.error('Customer name required'); return }
    setSaving(true)
    try {
      const { data: created } = await customerApi.create(toPayload(form))
      const amt = parseFloat(stripCommas(obAmount)) || 0
      if (amt > 0) {
        await customerApi.setOpeningBalance(created.id, { amount: amt, side: 'debit', as_of_date: obDate })
      }
      toast.success('Customer added')
      setShowModal(false)
      setForm(BLANK)
      setObAmount('')
      setObDate(new Date().toISOString().split('T')[0])
      // Unconditional: the fresh-cache gate's invalidation heuristic doesn't
      // reliably clear the list cache for every mutation shape (confirmed live —
      // a plain create could leave the list showing stale data for up to 5 min),
      // so force the very next read to hit the network instead of trusting it.
      bypassNextGets()
      load()
    } catch { toast.error('Failed to create customer') }
    finally { setSaving(false) }
  }

  const openEdit = (c: Customer) => {
    setEditId(c.id)
    setEditForm({
      name: c.name,
      customer_type: c.customer_type,
      email: c.email ?? '',
      phone: c.phone ?? '',
      address: c.address ?? '',
      // Server sends DECIMAL(15,4) as a bare "20000000.0000" — normalize it so
      // the edit modal shows the same commas the create modal does, without the
      // trailing zeros.
      credit_limit: normalizeAmountStr(c.credit_limit),
      receivable_account: c.receivable_account ?? '',
    })
    setShowEditModal(true)
  }

  const handleUpdate = async () => {
    if (!editForm.name.trim() || !editId) { toast.error('Customer name required'); return }
    setSaving(true)
    try {
      const updated = await customerApi.update(editId, toPayload(editForm))
      toast.success('Customer updated')
      setShowEditModal(false)
      if (selected?.id === editId) setSelected({ ...selected, ...updated.data })
      load()
    } catch { toast.error('Failed to update customer') }
    finally { setSaving(false) }
  }

  const handleDelete = async (c: Customer) => {
    if (!(await confirmDialog(`Delete customer "${c.name}"? This cannot be undone.`))) return
    try {
      await customerApi.delete(c.id)
      toast.success('Customer deleted')
      if (selected?.id === c.id) setSelected(null)
      load()
    } catch { toast.error('Cannot delete customer — they may have invoices or credits linked') }
  }

  const loadStatement = async (cId: string) => {
    setLoadingStmt(true)
    setStmtError(false)
    try {
      const { data } = await customerApi.statement(cId, { date_from: stmtFrom, date_to: stmtTo })
      if (!isCustomerStatement(data)) { setStatementData(null); setStmtError(true); return }
      setStatementData(data)
    } catch { setStatementData(null); setStmtError(true) }
    finally { setLoadingStmt(false) }
  }

  const downloadStatementPDF = async () => {
    if (!statementData || !selected) return
    const { jsPDF } = await import('jspdf')
    const { default: autoTable } = await import('jspdf-autotable')
    const { applyDocHeader, buildTableStyle, addDocFooter, pdfMoney, pdfQty, COLORS, TYPE, resolveOrgLogo } = await import('@/lib/pdfUtils')

    const doc = new jsPDF({ unit: 'mm', format: 'a4', orientation: 'landscape' })
    doc.setLineHeightFactor(1.15)
    const pageW = doc.internal.pageSize.getWidth() // 297mm in landscape

    // ── Brand / font helpers ───────────────────────────────────────────────────
    const toRgb = (hex?: string): [number,number,number] => {
      const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(hex ?? '')
      if (!m) return [249, 115, 22]
      return [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)]
    }
    const BRAND = toRgb(organisation?.brand_color) as [number,number,number]
    const DARK   = COLORS.DARK
    const MUTED  = COLORS.MUTED
    const LIGHT  = COLORS.LIGHT
    const RULE   = COLORS.RULE
    const tmpl   = organisation?.invoice_template ?? 'classic'

    // Same logo source as invoices: cached data-URL first, then the org URL.
    const logoData: string | null = await resolveOrgLogo(organisation?.logo)

    const pdfFont = organisation?.company_name_font?.toLowerCase().includes('times') ||
      ['Georgia','Playfair Display','Merriweather','Lora','Libre Baskerville','EB Garamond',
       'Crimson Text','Cinzel','Cormorant Garamond','Spectral'].includes(organisation?.company_name_font ?? '')
      ? 'times'
      : ['courier','JetBrains Mono','Fira Code'].includes(organisation?.company_name_font ?? '')
      ? 'courier' : 'helvetica'
    const isBold   = organisation?.company_name_font_bold !== false
    const isItalic = organisation?.company_name_font_italic === true
    const pdfStyle = isBold && isItalic ? 'bolditalic' : isBold ? 'bold' : isItalic ? 'italic' : 'normal'
    const fontSize = Math.max(8, Math.min(36, organisation?.company_name_font_size ?? 12))
    const nameColor: [number,number,number] = (() => {
      const c = organisation?.company_name_font_color
      if (!c || c === '#ffffff') return (tmpl === 'modern' || tmpl === 'minimal') ? DARK : COLORS.WHITE
      return toRgb(c)
    })()
    const displayName = organisation?.show_company_name_on_pdf === false
      ? '' : (organisation?.invoice_company_name?.trim() || organisation?.name || 'Audity')

    let y = applyDocHeader(doc, {
      tmpl, pageW, BRAND, DARK, MUTED,
      landscape: true,
      logoData,
      displayName,
      orgAddress: organisation?.address,
      orgEmail:   organisation?.email,
      orgPhone:   organisation?.phone,
      pdfFont,
      fontSize,
      pdfStyle,
      nameColor,
      companyFontUnderline: organisation?.company_name_font_underline,
      showCompanyName: organisation?.show_company_name_on_pdf !== false,
      docTitle: 'CUSTOMER STATEMENT',
      metaRows: [
        ['Customer',  selected.name],
        ['Ref',       selected.code],
        ['Period',    `${formatDate(stmtFrom)} – ${formatDate(stmtTo)}`],
        ['Generated', formatDate(new Date().toISOString().split('T')[0])],
      ],
    })

    // ── KPI summary cards — 3 equal-width cards side by side ──────────────────
    const fmtMoney = pdfMoney
    const kpis = [
      { label: 'Balance B/F',   value: fmtMoney(parseFloat(statementData.summary.opening_balance)), color: DARK },
      { label: 'Total Invoiced', value: fmtMoney(parseFloat(statementData.summary.total_invoiced)), color: DARK },
      { label: 'Total Paid',     value: fmtMoney(parseFloat(statementData.summary.total_paid)),     color: COLORS.GREEN },
      { label: 'Balance Due',    value: fmtMoney(parseFloat(statementData.summary.balance_due)),
        color: parseFloat(statementData.summary.balance_due) > 0 ? COLORS.RED : COLORS.GREEN },
    ] as const
    const kpiW = (pageW - 20) / 4
    kpis.forEach((k, i) => {
      const kx = 10 + i * kpiW
      doc.setFillColor(...LIGHT); doc.setDrawColor(...RULE); doc.setLineWidth(0.25)
      doc.roundedRect(kx, y, kpiW - 2, 22, 2, 2, 'FD')
      doc.setFontSize(TYPE.SMALL.size); doc.setFont(pdfFont, 'normal'); doc.setTextColor(...MUTED)
      doc.text(k.label.toUpperCase(), kx + (kpiW - 2) / 2, y + 7, { align: 'center' })
      doc.setFontSize(TYPE.H2.size); doc.setFont(pdfFont, 'bold'); doc.setTextColor(...k.color)
      doc.text(k.value, kx + (kpiW - 2) / 2, y + 16, { align: 'center' })
    })
    y += 26

    // ── Build combined chronological ledger ────────────────────────────────────
    type LedgerRow = [string, string, string, string, string, string, string, string, string, string]
    const ledger: LedgerRow[] = []
    const debitRowIndices: number[] = []
    const creditRowIndices: number[] = []
    const grandTotalRowIndex: number[] = []
    // Seed the running balance from the period's opening balance, and print it
    // as the ledger's first row, so the printed statement ties out from line
    // one instead of silently assuming the period started at zero.
    let runBalance = parseFloat(statementData.summary.opening_balance ?? '0')
    ledger.push(['', '', 'BALANCE BROUGHT FORWARD', '', '', '', '', '', '', fmtMoney(runBalance)])

    type Evt = { date: string; type: 'invoice' | 'payment' | 'debit' | 'return'; data: any }
    const events: Evt[] = []
    for (const inv of statementData.invoices)
      events.push({ date: inv.issue_date, type: 'invoice', data: inv })
    for (const p of statementData.payments)
      events.push({ date: p.received_at ? String(p.received_at).split('T')[0] : '', type: 'payment', data: p })
    for (const d of (statementData.debits ?? []))
      events.push({ date: d.debit_date, type: 'debit', data: d })
    for (const r of (statementData.returns ?? []))
      events.push({ date: r.created_at ? String(r.created_at).split('T')[0] : '', type: 'return', data: r })
    events.sort((a, b) => a.date.localeCompare(b.date))

    for (const e of events) {
      if (e.type === 'invoice') {
        const inv = e.data
        const invTotal = parseFloat(inv.total_amount)
        if (inv.items && inv.items.length > 0) {
          for (const item of inv.items) {
            runBalance += parseFloat(item.line_total)
            debitRowIndices.push(ledger.length)
            ledger.push([
              formatDate(e.date), inv.invoice_number,
              `Invoice · ${inv.status.replace('_', ' ')}`,
              item.product, pdfQty(item.qty),
              fmtMoney(parseFloat(item.unit_cost)),
              inv.sold_by || '—',
              fmtMoney(parseFloat(item.line_total)), '',
              fmtMoney(runBalance),
            ])
          }
          // the delivery charge and the VAT on it are in the invoice total but on no item line: their own row
          // so the running balance ties to what the invoice says
          const delivery = (parseFloat(inv.shipping_amount ?? '0') || 0) + (parseFloat(inv.shipping_tax_amount ?? '0') || 0)
          if (delivery > 0) {
            runBalance += delivery
            debitRowIndices.push(ledger.length)
            ledger.push([
              formatDate(e.date), inv.invoice_number, 'Invoice · delivery charge',
              (parseFloat(inv.shipping_tax_amount ?? '0') || 0) > 0 ? 'Delivery (incl. VAT on delivery)' : 'Delivery', '', '', inv.sold_by || '—',
              fmtMoney(delivery), '', fmtMoney(runBalance),
            ])
          }
        } else {
          runBalance += invTotal
          debitRowIndices.push(ledger.length)
          ledger.push([
            formatDate(e.date), inv.invoice_number,
            `Invoice · ${inv.status.replace('_', ' ')}`,
            '', '', '', inv.sold_by || '—',
            fmtMoney(invTotal), '', fmtMoney(runBalance),
          ])
        }
      } else if (e.type === 'payment') {
        const p = e.data
        runBalance -= parseFloat(p.amount)
        creditRowIndices.push(ledger.length)
        ledger.push([
          formatDate(e.date),
          p.invoice_number || p.reference || '—',
          `Payment · ${p.method.replace('_', ' ')}`,
          '', '', '', '',
          '', fmtMoney(parseFloat(p.amount)), fmtMoney(runBalance),
        ])
      } else if (e.type === 'return') {
        const r = e.data
        runBalance -= parseFloat(r.amount)
        creditRowIndices.push(ledger.length)
        ledger.push([
          formatDate(e.date), r.invoice_number || '—',
          `Return${r.reason ? ` · ${r.reason}` : ''}`,
          '', '', '', '',
          '', fmtMoney(parseFloat(r.amount)), fmtMoney(runBalance),
        ])
      } else {
        const d = e.data
        runBalance += parseFloat(d.amount)
        debitRowIndices.push(ledger.length)
        ledger.push([
          formatDate(e.date), d.reference || '—',
          d.description || 'Manual Debit',
          '', '', '', '',
          fmtMoney(parseFloat(d.amount)), '', fmtMoney(runBalance),
        ])
      }
    }

    // Grand Total row — Debit/Credit are in-period movement only (matches the
    // reviewer's actual figures for the period); Balance is the true running
    // total including brought-forward, so it lines up with the ledger rows
    // above it and with summary.balance_due, not just this period's movement.
    const totalCharged = parseFloat(statementData.summary.total_charged)
    const totalCredit  = parseFloat(statementData.summary.total_paid) + parseFloat(statementData.summary.total_returns ?? '0')
    grandTotalRowIndex.push(ledger.length)
    ledger.push(['', '', 'GRAND TOTAL', '', '', '', '',
      fmtMoney(totalCharged), fmtMoney(totalCredit),
      fmtMoney(runBalance)])

    const ts = buildTableStyle(BRAND, pdfFont, { landscape: true })
    autoTable(doc, {
      ...ts,
      startY: y,
      head: [['Trans Date', 'Trans Ref', 'Description', 'Product', 'Qty', 'Unit Cost', 'Sold By', 'Debit', 'Credit', 'Balance']],
      body: ledger,
      columnStyles: {
        0: { cellWidth: 22 },
        1: { cellWidth: 28, fontStyle: 'bold' as const },
        2: { cellWidth: 32 },
        3: { cellWidth: 34 },
        4: { halign: 'right' as const, cellWidth: 14 },
        5: { halign: 'right' as const, cellWidth: 26 },
        6: { cellWidth: 24 },
        7: { halign: 'right' as const, cellWidth: 27 },
        8: { halign: 'right' as const, cellWidth: 27 },
        9: { halign: 'right' as const, cellWidth: 33, fontStyle: 'bold' as const },
      },
      didParseCell: (data: any) => {
        if (grandTotalRowIndex.includes(data.row.index)) {
          data.cell.styles.fontStyle = 'bold'
          data.cell.styles.fillColor = LIGHT
        }
        if (data.section === 'body' && debitRowIndices.includes(data.row.index) && data.column.index === 7) {
          data.cell.styles.textColor = COLORS.RED
        }
        if (data.section === 'body' && creditRowIndices.includes(data.row.index) && data.column.index === 8) {
          data.cell.styles.textColor = COLORS.GREEN
        }
      },
    })

    // Store credit is its own table: credit the customer holds, never netted against what they owe.
    const credit = statementData.store_credit
    if (credit && (credit.lines.length > 0 || Number(credit.closing) !== 0)) {
      autoTable(doc, {
        ...ts,
        startY: ((doc as any).lastAutoTable?.finalY ?? y) + 8,
        head: [['Store credit (not part of the amount owed)', 'Reference', 'Amount', 'Credit balance']],
        body: [
          ['Brought forward', '', '', fmtMoney(parseFloat(credit.opening))],
          ...credit.lines.map((l: any) => [
            `${formatDate(l.date)} · ${l.type_label}`, l.reference || '', fmtMoney(parseFloat(l.amount)), fmtMoney(parseFloat(l.balance)),
          ]),
        ],
        columnStyles: { 2: { halign: 'right' as const }, 3: { halign: 'right' as const } },
      })
    }

    // ── Footer (every page, with brand accent bar on last page) ────────────────
    addDocFooter(doc, {
      orgName: organisation?.name ?? 'Company',
      docTitle: 'CUSTOMER STATEMENT',
      docRef: `${formatDate(stmtFrom)} – ${formatDate(stmtTo)}`,
      BRAND,
      pdfFont,
      landscape: true,
    })

    await saveBlobFile(doc.output('blob'), `statement-${selected.code}-${stmtFrom}-${stmtTo}.pdf`)
  }

  const handleRecordDebit = async () => {
    if (!selected || !debitForm.amount || !debitForm.debit_date) { toast.error('Amount and date required'); return }
    setSavingDebit(true)
    try {
      const [d, m, y] = debitForm.debit_date.includes('/') ? debitForm.debit_date.split('/') : [null, null, null]
      const isoDate = d ? `${y}-${m}-${d}` : debitForm.debit_date
      await customerApi.recordDebit(selected.id, { ...debitForm, debit_date: isoDate, amount: debitForm.amount })
      toast.success('Debit recorded')
      setShowDebitModal(false)
      setDebitForm({ amount: '', reference: '', description: '', debit_date: new Date().toISOString().split('T')[0] })
      // Refresh statement if open
      if (showStatement) loadStatement(selected.id)
    } catch (err: any) {
      const msg = err?.response?.data?.error
      toast.error(typeof msg === 'string' ? msg : 'Failed to record debit')
    } finally { setSavingDebit(false) }
  }

  const openStatement = (c: Customer) => {
    setSelected(c)
    setStatementData(null)
    setStmtError(false)
    setShowStatement(true)
    loadStatement(c.id)
  }

  const creditUtilPct = (c: Customer) => {
    const limit = parseFloat(c.credit_limit)
    const used = parseFloat(c.outstanding_balance)
    if (!limit) return 0
    return Math.min(100, (used / limit) * 100)
  }

  return (
    <div className="space-y-6">
      {/* Header (the designer's "Customers & Receipts": title, Client Type, All / Outstanding Balance tabs, score keys) */}
      <div className="flex flex-col sm:flex-row sm:items-center gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">Customers &amp; Receipts</h1>
          <p className="text-slate-400 text-sm">{customers.length} customer{customers.length !== 1 ? 's' : ''}</p>
        </div>
        <div className="sm:ml-auto flex items-center gap-2">
          <button onClick={() => { bypassNextGets(); load() }} disabled={loading} className="btn-ghost p-2 text-slate-400 hover:text-white" title="Refresh">
            <RefreshCw size={16} className={loading ? 'animate-spin' : ''} />
          </button>
          <ExportButton endpoint="/customers/" filename="customers" />
          <button className="btn-primary" onClick={() => setShowModal(true)}>
            <Plus size={16} /> New Customer
          </button>
        </div>
      </div>

      {/* Filters */}
      <div className="flex flex-col sm:flex-row sm:flex-wrap sm:items-center gap-3">
        <select className="input max-w-xs" aria-label="Client type" value={typeFilter} onChange={(e) => setTypeFilter(e.target.value)}>
          <option value="">Client Type</option>
          {CUSTOMER_TYPES.map((t) => (
            <option key={t} value={t}>{t}</option>
          ))}
        </select>
        <div className="relative flex-1 min-w-[14rem] max-w-sm">
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-500" />
          <input
            className="input pl-9"
            placeholder="Search customers…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>
        <SortSelect
          value={sortBy}
          onChange={setSortBy}
          options={[
            { label: 'Name A–Z', value: 'name' },
            { label: 'Name Z–A', value: '-name' },
            { label: 'Outstanding ↓', value: '-outstanding_balance' },
            { label: 'Outstanding ↑', value: 'outstanding_balance' },
            { label: 'Newest first', value: '-created_at' },
            { label: 'Oldest first', value: 'created_at' },
          ]}
        />
      </div>

      <div className="ds-tabs" role="tablist" aria-label="Customer list" style={{ marginBottom: 0 }}>
        <button role="tab" aria-selected={!outstandingOnly} className="ds-tab" onClick={() => setOutstandingOnly(false)}>All</button>
        <button role="tab" aria-selected={outstandingOnly} className="ds-tab" onClick={() => setOutstandingOnly(true)}>Outstanding Balance</button>
      </div>

      <div className="flex flex-wrap items-center gap-x-5 gap-y-1 text-sm" aria-label="Score keys">
        <span className="font-semibold text-slate-300 uppercase tracking-wide text-xs">Score keys</span>
        {[
          { label: 'Very Good', color: 'var(--ds-good)' },
          { label: 'Fair', color: 'var(--ds-warn)' },
          { label: 'Poor', color: 'var(--ds-bad)' },
        ].map((k) => (
          <span key={k.label} className="inline-flex items-center gap-1.5 text-slate-300">
            <span aria-hidden="true" style={{ width: 12, height: 12, borderRadius: 999, background: k.color, display: 'inline-block' }} />
            {k.label}
          </span>
        ))}
      </div>

      {/* Table */}
      <div className="card p-0 overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-surface-700">
                {['Customer', 'Type', 'Score', 'Phone', 'Credit Limit', 'Outstanding', 'Available', 'Credit Usage', ''].map((h) => (
                  <th key={h} className="px-5 py-3.5 text-left text-xs font-semibold text-slate-400 uppercase tracking-wider">
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {loading ? (
                Array.from({ length: 6 }).map((_, i) => (
                  <tr key={i} className="table-row">
                    {Array.from({ length: 9 }).map((_, j) => (
                      <td key={j} className="px-5 py-3.5">
                        <div className="h-4 bg-surface-700 rounded animate-pulse w-20" />
                      </td>
                    ))}
                  </tr>
                ))
              ) : customers.length === 0 ? (
                <tr>
                  <td colSpan={9} className="px-5 py-12 text-center">
                    <Users size={32} className="mx-auto mb-2 text-slate-600" />
                    <p className="text-slate-500">No customers yet</p>
                  </td>
                </tr>
              ) : (
                customers.map((c) => {
                  const pct = creditUtilPct(c)
                  return (
                    <tr key={c.id} className="table-row cursor-pointer" onClick={() => setSelected(c)}>
                      <td className="px-5 py-3.5">
                        <p className="font-medium text-white">{c.name}</p>
                        <p className="text-xs text-slate-500">{c.code}</p>
                      </td>
                      <td className="px-5 py-3.5">
                        <span className={getStatusColor(c.customer_type === 'retail' ? 'confirmed' : c.customer_type === 'wholesale' ? 'credit' : 'returned')}>
                          {c.customer_type}
                        </span>
                      </td>
                      <td className="px-5 py-3.5">
                        <div className="flex items-center gap-1.5">
                          <CreditScoreWheel score={c.credit_score} size={30} />
                          {c.credit_score != null && (
                            <span className={`text-[10px] font-medium ${creditScoreColor(c.credit_score).text}`}>
                              {creditScoreColor(c.credit_score).label}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="px-5 py-3.5 text-slate-400">{c.phone || '—'}</td>
                      <td className="px-5 py-3.5 text-slate-300">{formatCurrency(c.credit_limit)}</td>
                      <td className="px-5 py-3.5 text-red-400">{formatCurrency(c.outstanding_balance)}</td>
                      <td className="px-5 py-3.5 text-emerald-400">{formatCurrency(c.available_credit)}</td>
                      <td className="px-5 py-3.5 min-w-[120px]">
                        <div className="flex items-center gap-2">
                          <div className="flex-1 h-1.5 bg-surface-700 rounded-full overflow-hidden">
                            <div
                              className={`h-full rounded-full transition-all ${
                                pct > 80 ? 'bg-red-500' : pct > 50 ? 'bg-amber-500' : 'bg-emerald-500'
                              }`}
                              style={{ width: `${pct}%` }}
                            />
                          </div>
                          <span className="text-xs text-slate-500 w-8">{pct.toFixed(0)}%</span>
                        </div>
                      </td>
                      <td className="px-5 py-3.5">
                        {c.is_credit_blocked && (
                          <span className="badge-red text-[10px]">Blocked</span>
                        )}
                      </td>
                      <td className="px-5 py-3.5" onClick={(e) => e.stopPropagation()}>
                        <button
                          onClick={() => handleDelete(c)}
                          className="p-1.5 text-slate-600 hover:text-red-400 hover:bg-red-500/10 rounded-lg transition-colors"
                          title="Delete customer"
                        >
                          <Trash2 size={13} />
                        </button>
                      </td>
                    </tr>
                  )
                })
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Detail drawer */}
      {selected && (
        <div
          className="fixed inset-0 z-40 flex justify-end"
          onClick={() => setSelected(null)}
        >
          <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" />
          <aside
            className="relative w-full max-w-md bg-surface-900 border-l border-surface-700 shadow-2xl overflow-y-auto"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="p-6 space-y-5">
              <div className="flex items-start justify-between">
                <div>
                  <h2 className="text-xl font-bold text-white">{selected.name}</h2>
                  <p className="text-slate-400 text-sm">{selected.code} · {selected.customer_type}</p>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    onClick={() => openStatement(selected)}
                    className="flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-brand-500/40 text-brand-400 hover:bg-brand-500/10 text-xs font-medium transition-colors"
                    title="View Statement"
                  >
                    <FileText size={13} /> Statement
                  </button>
                  <button onClick={() => openEdit(selected)} className="btn-ghost p-1.5 text-slate-400 hover:text-white" title="Edit">
                    <Pencil size={15} />
                  </button>
                  <button onClick={() => handleDelete(selected)} className="btn-ghost p-1.5 text-slate-400 hover:text-red-400" title="Delete">
                    <Trash2 size={15} />
                  </button>
                  <button onClick={() => setSelected(null)} className="btn-ghost p-1.5 text-slate-400 hover:text-white">
                    <X size={18} />
                  </button>
                </div>
              </div>

              {/* Stats */}
              <div className="grid grid-cols-2 gap-3">
                {[
                  { label: 'Credit Limit', value: formatCurrency(selected.credit_limit), color: 'text-white' },
                  { label: 'Outstanding', value: formatCurrency(selected.outstanding_balance), color: 'text-red-400' },
                  { label: 'Available', value: formatCurrency(selected.available_credit), color: 'text-emerald-400' },
                  { label: 'Credit %', value: `${creditUtilPct(selected).toFixed(1)}%`, color: creditUtilPct(selected) > 80 ? 'text-red-400' : 'text-slate-200' },
                ].map(({ label, value, color }) => (
                  <div key={label} className="bg-surface-800 rounded-xl p-4">
                    <p className="text-xs text-slate-500 mb-1">{label}</p>
                    <p className={`text-lg font-bold ${color}`}>{value}</p>
                  </div>
                ))}
                {/* Credit Score card — spans full width */}
                <div className="col-span-2 bg-surface-800 rounded-xl p-4 flex items-center gap-4">
                  <CreditScoreWheel score={selected.credit_score} size={52} />
                  <div>
                    <p className="text-xs text-slate-500 mb-0.5">Credit Score</p>
                    {selected.credit_score != null ? (
                      <>
                        <p className={`text-2xl font-bold ${creditScoreColor(selected.credit_score).text}`}>
                          {selected.credit_score}
                          <span className="text-sm font-normal text-slate-500"> / 100</span>
                        </p>
                        <p className={`text-xs font-medium ${creditScoreColor(selected.credit_score).text}`}>
                          {creditScoreColor(selected.credit_score).label}
                        </p>
                      </>
                    ) : (
                      <p className="text-slate-500 text-sm">No history</p>
                    )}
                  </div>
                </div>
              </div>

              {/* Store credit: balance, top-up, history, pay-out */}
              <StoreCreditPanel
                customerId={selected.id}
                customerName={selected.name}
                canTopUp={canWriteCustomers}
                canDecide={isManagerOrAbove}
                onChanged={() => load(true)}
              />

              {/* Info */}
              <div className="space-y-2 text-sm">
                {[
                  { label: 'Email', value: selected.email || '—' },
                  { label: 'Phone', value: selected.phone || '—' },
                  { label: 'Shipping Address', value: selected.address || '—' },
                  { label: 'Status', value: selected.is_credit_blocked ? 'Credit Blocked' : 'Active' },
                ].map(({ label, value }) => (
                  <div key={label} className="flex justify-between py-2 border-b border-surface-700">
                    <span className="text-slate-400">{label}</span>
                    <span className="text-white font-medium text-right max-w-[60%]">{value}</span>
                  </div>
                ))}
              </div>

              {/* Account actions */}
              <div className="pt-1">
                <p className="text-[10px] text-slate-500 uppercase tracking-wider mb-2">Account Actions</p>
                <button
                  onClick={() => setShowDebitModal(true)}
                  className="w-full flex items-center justify-between px-4 py-3 rounded-xl border border-orange-500/30 bg-orange-500/5 hover:bg-orange-500/10 transition-colors group"
                >
                  <div className="flex items-center gap-3">
                    <div className="w-8 h-8 rounded-lg bg-orange-500/15 flex items-center justify-center">
                      <MinusCircle size={15} className="text-brand-400" />
                    </div>
                    <div className="text-left">
                      <p className="text-sm font-medium text-white">Issue Debit Note</p>
                      <p className="text-[10px] text-slate-500">Raise a charge against this account</p>
                    </div>
                  </div>
                  <ChevronRight size={14} className="text-slate-500 group-hover:text-brand-400 transition-colors" />
                </button>
                <button
                  onClick={() => setBalanceParty(selected)}
                  className="w-full flex items-center justify-between px-4 py-3 mt-2 rounded-xl border border-brand-500/30 bg-brand-500/5 hover:bg-brand-500/10 transition-colors group"
                >
                  <div className="flex items-center gap-3">
                    <div className="w-8 h-8 rounded-lg bg-brand-500/15 flex items-center justify-center">
                      <Scale size={15} className="text-brand-400" />
                    </div>
                    <div className="text-left">
                      <p className="text-sm font-medium text-white">Adjust Opening Balance</p>
                      <p className="text-[10px] text-slate-500">Correct the take-on figure for this customer</p>
                    </div>
                  </div>
                  <ChevronRight size={14} className="text-slate-500 group-hover:text-brand-400 transition-colors" />
                </button>
              </div>
            </div>
          </aside>
        </div>
      )}

      {/* Edit modal */}
      {showEditModal && (
        <div className="fixed inset-0 z-[60] flex items-center justify-center p-4">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => setShowEditModal(false)} />
          <div className="relative card w-full max-w-lg p-6 space-y-5">
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-bold text-white">Edit Customer</h2>
              <button onClick={() => setShowEditModal(false)} className="text-slate-400 hover:text-white">
                <X size={20} />
              </button>
            </div>

            <div className="grid grid-cols-2 gap-4">
              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Full Name *<FieldTooltip text="The person or business name. This appears on all their invoices and account statements." /></label>
                <input className="input" value={editForm.name} onChange={(e) => setEditForm({ ...editForm, name: e.target.value })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Type<FieldTooltip text="Categorise your customer — Retail for individuals, Wholesale for bulk buyers, Corporate for businesses. Helps with filtering and pricing decisions." /></label>
                <select className="input" value={editForm.customer_type} onChange={(e) => setEditForm({ ...editForm, customer_type: e.target.value })}>
                  {CUSTOMER_TYPES.map((t) => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Credit Limit<FieldTooltip text="The maximum amount this customer is allowed to owe you at any time. Set to 0 to block credit sales. The app warns you when they approach this limit." /></label>
                <AmountInput className="input" value={editForm.credit_limit}
                  onChange={(v) => setEditForm({ ...editForm, credit_limit: v })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Phone<FieldTooltip text="Customer's phone number. Shown on invoices and useful for follow-ups." /></label>
                <input className="input" value={editForm.phone} onChange={(e) => setEditForm({ ...editForm, phone: e.target.value })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Email<FieldTooltip text="Customer's email. Used to send invoices and payment links directly from the app." /></label>
                <input type="email" className="input" value={editForm.email} onChange={(e) => setEditForm({ ...editForm, email: e.target.value })} />
              </div>
              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Shipping Address<FieldTooltip text="The customer's shipping/delivery address. Printed on invoices and delivery notes." /></label>
                <textarea className="input resize-none" rows={2} value={editForm.address}
                  onChange={(e) => setEditForm({ ...editForm, address: e.target.value })} />
              </div>
              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Receivable Account<FieldTooltip text="The GL control account this customer's balance posts to. Leave on the organisation default unless this customer should be tracked in its own receivable account." /></label>
                <GLAccountSelect value={editForm.receivable_account}
                  onChange={(v) => setEditForm({ ...editForm, receivable_account: v })} />
              </div>
            </div>

            <div className="flex gap-3 pt-1">
              <button className="flex-1 py-2.5 rounded-xl border border-surface-600 text-slate-400 hover:text-white hover:border-surface-500 transition-colors text-sm"
                onClick={() => setShowEditModal(false)}>Cancel</button>
              <button className="btn-primary flex-1 py-2.5 justify-center disabled:opacity-50" onClick={handleUpdate} disabled={saving}>
                {saving ? <Loader2 size={16} className="animate-spin" /> : 'Save Changes'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Statement modal */}
      {showStatement && selected && (
        <div className={['fixed inset-0 z-[60] flex items-center justify-center', stmtMaximized ? '' : 'p-4'].join(' ')}>
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => { setShowStatement(false); setStmtMaximized(false) }} />
          <div className={[
            'relative bg-surface-900 border border-surface-700 shadow-2xl flex flex-col transition-all duration-200',
            stmtMaximized
              ? 'w-full h-full rounded-none'
              : 'w-full max-w-3xl max-h-[90vh] rounded-2xl',
          ].join(' ')}>
            {/* Header */}
            <div className="flex items-center justify-between px-6 py-4 border-b border-surface-700 shrink-0">
              <div>
                <h2 className="text-lg font-bold text-white">{selected.name} — Statement</h2>
                <p className="text-xs text-slate-500">{selected.code}</p>
              </div>
              <div className="flex items-center gap-2">
                {statementData && (
                  <button
                    onClick={downloadStatementPDF}
                    className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold transition-colors"
                    title="Export PDF"
                  >
                    <Download size={13} /> Export PDF
                  </button>
                )}
                <button
                  onClick={() => setStmtMaximized((v) => !v)}
                  className="btn-ghost p-2"
                  title={stmtMaximized ? 'Restore' : 'Expand'}
                >
                  {stmtMaximized ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
                </button>
                <button onClick={() => { setShowStatement(false); setStmtMaximized(false) }} className="btn-ghost p-2"><X size={18} /></button>
              </div>
            </div>
            {/* Date range controls */}
            <div className="px-6 pt-4 flex gap-3 items-end flex-wrap">
              <div>
                <label className="label text-xs">From</label>
                <DateInput value={stmtFrom} onChange={(v) => setStmtFrom(v)} />
              </div>
              <div>
                <label className="label text-xs">To</label>
                <DateInput value={stmtTo} onChange={(v) => setStmtTo(v)} />
              </div>
              <button
                onClick={() => loadStatement(selected.id)}
                disabled={loadingStmt}
                className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-brand-500 text-white text-xs font-semibold hover:bg-brand-600 transition-colors disabled:opacity-60"
              >
                {loadingStmt ? <Loader2 size={13} className="animate-spin" /> : <RefreshCw size={13} />}
                Refresh
              </button>
            </div>
            {/* Body */}
            <div className="flex-1 overflow-y-auto px-6 py-4 space-y-5">
              {loadingStmt ? (
                <div className="space-y-2">{Array.from({ length: 4 }).map((_, i) => (
                  <div key={i} className="h-10 bg-surface-800 rounded-lg animate-pulse" />
                ))}</div>
              ) : stmtError ? (
                <div role="alert" className="rounded-xl border border-red-500/30 bg-red-500/10 p-5 text-center space-y-3">
                  <p className="text-sm text-red-400">We could not load this statement. Check your connection and try again.</p>
                  <div className="flex justify-center"><button type="button" onClick={() => loadStatement(selected.id)} className="btn-secondary text-xs">Retry</button></div>
                </div>
              ) : !statementData ? null : (
                <>
                  {/* Summary KPIs — row 1 */}
                  <div className="grid grid-cols-2 sm:grid-cols-6 gap-3">
                    {[
                      { label: 'Balance B/F', value: formatCurrency(statementData.summary.opening_balance ?? '0'), color: 'text-slate-300', sub: `Before ${formatDate(stmtFrom)}` },
                      { label: 'Total Invoiced', value: formatCurrency(statementData.summary.total_invoiced), color: 'text-red-400', sub: `${statementData.invoices.length} invoice${statementData.invoices.length !== 1 ? 's' : ''}` },
                      { label: 'Discounts Given', value: formatCurrency(statementData.summary.total_discounts ?? '0'), color: 'text-green-400', sub: 'Savings on invoices' },
                      { label: 'VAT Charged', value: formatCurrency(statementData.summary.total_tax ?? '0'), color: 'text-blue-400', sub: 'Tax on invoices' },
                      { label: 'Total Paid', value: formatCurrency(statementData.summary.total_paid), color: 'text-green-400', sub: `${statementData.payments.length} payment${statementData.payments.length !== 1 ? 's' : ''}` },
                      { label: 'Balance Due', value: formatCurrency(statementData.summary.balance_due), color: parseFloat(statementData.summary.balance_due) > 0 ? 'text-brand-400' : 'text-green-400', sub: parseFloat(statementData.summary.balance_due) > 0 ? 'Outstanding' : 'Settled' },
                    ].map(({ label, value, color, sub }) => (
                      <div key={label} className="bg-surface-800 rounded-xl p-3 text-center">
                        <p className="text-[10px] text-slate-500 mb-1 leading-tight">{label}</p>
                        <p className={`text-sm font-bold ${color}`}>{value}</p>
                        <p className="text-[10px] text-slate-600 mt-0.5">{sub}</p>
                      </div>
                    ))}
                  </div>

                  <StatementStoreCredit credit={statementData.store_credit} />

                  {/* Summary panels — Payment / Debit / Credit */}
                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                    {/* Payment Summary */}
                    <div className="bg-surface-800 rounded-xl p-3 space-y-2">
                      <p className="text-[10px] text-slate-500 uppercase tracking-wider font-semibold">Payment Summary</p>
                      {statementData.payments.length === 0 ? (
                        <p className="text-[11px] text-slate-600">No payments recorded</p>
                      ) : (
                        <>
                          {Object.entries(statementData.summary.payment_by_method ?? {}).map(([method, amount]) => (
                            <div key={method} className="flex justify-between items-center">
                              <span className="text-[11px] text-slate-400 capitalize">{method}</span>
                              <span className="text-[11px] font-semibold text-green-400">{formatCurrency(amount as string)}</span>
                            </div>
                          ))}
                          <div className="flex justify-between items-center border-t border-surface-700 pt-1.5 mt-1">
                            <span className="text-[11px] text-slate-300 font-semibold">Total</span>
                            <span className="text-[11px] font-bold text-green-400">{formatCurrency(statementData.summary.total_paid)}</span>
                          </div>
                        </>
                      )}
                    </div>
                    {/* Debit Summary */}
                    <div className="bg-surface-800 rounded-xl p-3 space-y-2">
                      <p className="text-[10px] text-slate-500 uppercase tracking-wider font-semibold">Debit Summary</p>
                      {(statementData.debits ?? []).length === 0 ? (
                        <p className="text-[11px] text-slate-600">No manual debits recorded</p>
                      ) : (
                        <>
                          {(statementData.debits ?? []).map((d: any) => (
                            <div key={d.id} className="flex justify-between items-start gap-2">
                              <span className="text-[11px] text-slate-400 truncate">{d.description || d.reference || 'Manual Debit'}</span>
                              <span className="text-[11px] font-semibold text-white whitespace-nowrap">{formatCurrency(d.amount)}</span>
                            </div>
                          ))}
                          <div className="flex justify-between items-center border-t border-surface-700 pt-1.5 mt-1">
                            <span className="text-[11px] text-slate-300 font-semibold">Total</span>
                            <span className="text-[11px] font-bold text-white">{formatCurrency(statementData.summary.total_debits ?? '0')}</span>
                          </div>
                        </>
                      )}
                    </div>
                    {/* Credit / Returns Summary */}
                    <div className="bg-surface-800 rounded-xl p-3 space-y-2">
                      <p className="text-[10px] text-slate-500 uppercase tracking-wider font-semibold">Credit Summary</p>
                      {(statementData.returns ?? []).length === 0 ? (
                        <p className="text-[11px] text-slate-600">No returns or credits recorded</p>
                      ) : (
                        <>
                          {(statementData.returns ?? []).map((r: any) => (
                            <div key={r.id} className="flex justify-between items-start gap-2">
                              <span className="text-[11px] text-slate-400 truncate">{r.invoice_number} {r.reason ? `· ${r.reason}` : ''}</span>
                              <span className="text-[11px] font-semibold text-blue-400 whitespace-nowrap">{formatCurrency(r.amount)}</span>
                            </div>
                          ))}
                          <div className="flex justify-between items-center border-t border-surface-700 pt-1.5 mt-1">
                            <span className="text-[11px] text-slate-300 font-semibold">Total Returns</span>
                            <span className="text-[11px] font-bold text-blue-400">{formatCurrency(statementData.summary.total_returns ?? '0')}</span>
                          </div>
                        </>
                      )}
                    </div>
                  </div>

                  {/* Combined transaction ledger */}
                  <div>
                    <p className="text-xs text-slate-500 uppercase tracking-wider mb-2">Transaction History</p>
                    {(() => {
                      type Evt = { date: string; type: 'invoice' | 'payment' | 'debit' | 'return'; data: any }
                      const events: Evt[] = []
                      for (const inv of statementData.invoices) events.push({ date: inv.issue_date, type: 'invoice', data: inv })
                      for (const p of statementData.payments) events.push({ date: p.received_at ? String(p.received_at).split('T')[0] : '', type: 'payment', data: p })
                      for (const d of (statementData.debits ?? [])) events.push({ date: d.debit_date, type: 'debit', data: d })
                      for (const r of (statementData.returns ?? [])) events.push({ date: r.created_at ? String(r.created_at).split('T')[0] : '', type: 'return', data: r })
                      events.sort((a, b) => a.date.localeCompare(b.date))
                      // Seed from the period's opening balance so the running
                      // total ties out from the first row instead of silently
                      // assuming the period started at zero.
                      let balance = parseFloat(statementData.summary.opening_balance ?? '0')
                      return events.length === 0 && balance === 0 ? (
                        <p className="text-slate-600 text-sm text-center py-4">No transactions in this period</p>
                      ) : (
                        <div className="overflow-x-auto rounded-lg border border-surface-700/50">
                          <table className="w-full text-xs" style={{ tableLayout: 'fixed', minWidth: '820px' }}>
                            <colgroup>
                              <col style={{ width: '7%' }}  />  {/* Date */}
                              <col style={{ width: '10%' }} />  {/* Reference */}
                              <col style={{ width: '20%' }} />  {/* Product / Description */}
                              <col style={{ width: '4%' }}  />  {/* Qty */}
                              <col style={{ width: '10%' }} />  {/* Unit Cost */}
                              <col style={{ width: '8%' }}  />  {/* Pay Method */}
                              <col style={{ width: '9%' }}  />  {/* Sold By */}
                              <col style={{ width: '10%' }} />  {/* Debit */}
                              <col style={{ width: '10%' }} />  {/* Credit */}
                              <col style={{ width: '12%' }} />  {/* Balance */}
                            </colgroup>
                            <thead>
                              <tr className="border-b-2 border-surface-700 bg-surface-800/60">
                                {[
                                  { h: 'Date',                  right: false },
                                  { h: 'Reference',             right: false },
                                  { h: 'Product / Description', right: false },
                                  { h: 'Qty',                   right: true  },
                                  { h: 'Unit Cost',             right: true  },
                                  { h: 'Pay Method',            right: false },
                                  { h: 'Sold By',               right: false },
                                  { h: 'Debit',                 right: true  },
                                  { h: 'Credit',                right: true  },
                                  { h: 'Balance',               right: true  },
                                ].map(({ h, right }) => (
                                  <th
                                    key={h}
                                    className={`px-2 py-2.5 text-slate-400 font-semibold text-[10px] uppercase tracking-wider overflow-hidden text-ellipsis whitespace-nowrap ${right ? 'text-right' : 'text-left'}`}
                                  >{h}</th>
                                ))}
                              </tr>
                            </thead>
                            <tbody>
                              <tr className="border-b border-surface-700/40 bg-surface-800/40">
                                <td colSpan={9} className="px-2 py-2 font-semibold text-slate-400 text-right text-[11px]">Balance Brought Forward</td>
                                <td className={`px-2 py-2 text-right font-semibold whitespace-nowrap ${balance > 0 ? 'text-brand-400' : 'text-green-400'}`}>{formatCurrency(balance)}</td>
                              </tr>
                              {events.map((e, ei) => {
                                if (e.type === 'invoice') {
                                  const inv = e.data
                                  const hasItems = inv.items && inv.items.length > 0
                                  const rows: JSX.Element[] = []
                                  if (hasItems) {
                                    for (const item of inv.items) {
                                      balance += parseFloat(item.line_total)
                                      const disc = parseFloat(item.discount_amount ?? '0')
                                      const vat  = parseFloat(item.tax_amount ?? '0')
                                      rows.push(
                                        <tr key={`item-${ei}-${item.product}`} className="border-b border-surface-700/40 hover:bg-surface-700/20 transition-colors">
                                          <td className="px-2 py-2.5 text-slate-400 whitespace-nowrap overflow-hidden">{formatDate(e.date)}</td>
                                          <td className="px-2 py-2.5 font-mono text-brand-400 text-[11px] overflow-hidden text-ellipsis whitespace-nowrap">{inv.invoice_number}</td>
                                          <td className="px-2 py-2.5 text-slate-300 overflow-hidden">
                                            <span className="font-medium block truncate">{item.product}</span>
                                            {(disc > 0 || vat > 0) && (
                                              <span className="text-[10px] text-slate-500 flex gap-1 flex-wrap">
                                                {disc > 0 && <span className="text-green-500">−{formatCurrency(disc)} disc</span>}
                                                {vat > 0  && <span className="text-blue-400">+{formatCurrency(vat)} VAT</span>}
                                              </span>
                                            )}
                                          </td>
                                          <td className="px-2 py-2.5 text-slate-400 text-right whitespace-nowrap">{item.qty}</td>
                                          <td className="px-2 py-2.5 text-slate-400 text-right whitespace-nowrap">{formatCurrency(parseFloat(item.unit_cost))}</td>
                                          <td className="px-2 py-2.5 text-slate-600 text-[11px]">—</td>
                                          <td className="px-2 py-2.5 text-slate-400 text-[11px] overflow-hidden text-ellipsis whitespace-nowrap">{inv.sold_by || '—'}</td>
                                          <td className="px-2 py-2.5 text-red-400 text-right whitespace-nowrap font-medium">{formatCurrency(parseFloat(item.line_total))}</td>
                                          <td className="px-2 py-2.5" />
                                          <td className={`px-2 py-2.5 text-right font-semibold whitespace-nowrap ${balance > 0 ? 'text-brand-400' : 'text-green-400'}`}>{formatCurrency(balance)}</td>
                                        </tr>
                                      )
                                    }
                                    const delivery = (parseFloat(inv.shipping_amount ?? '0') || 0) + (parseFloat(inv.shipping_tax_amount ?? '0') || 0)
                                    if (delivery > 0) {
                                      // delivery and its VAT are in the invoice total but on no item line
                                      balance += delivery
                                      rows.push(
                                        <tr key={`ship-${ei}`} className="border-b border-surface-700/40 hover:bg-surface-700/20" data-testid="statement-delivery-row">
                                          <td className="px-2 py-2.5 text-slate-400 whitespace-nowrap">{formatDate(e.date)}</td>
                                          <td className="px-2 py-2.5 font-mono text-brand-400 text-[11px] whitespace-nowrap">{inv.invoice_number}</td>
                                          <td className="px-2 py-2.5 text-slate-300 overflow-hidden">
                                            <span className="font-medium block truncate">Delivery</span>
                                            {(parseFloat(inv.shipping_tax_amount ?? '0') || 0) > 0 && (
                                              <span className="text-[10px] text-blue-400">
                                                {deliveryFigures(inv).vatOnTop > 0
                                                  ? `+${formatCurrency(deliveryFigures(inv).vatOnTop)} VAT on delivery`
                                                  : `includes ${formatCurrency(deliveryFigures(inv).vatIncluded)} VAT`}
                                              </span>
                                            )}
                                          </td>
                                          <td className="px-2 py-2.5" /><td className="px-2 py-2.5" /><td className="px-2 py-2.5" />
                                          <td className="px-2 py-2.5 text-slate-400 text-[11px] overflow-hidden text-ellipsis whitespace-nowrap">{inv.sold_by || '—'}</td>
                                          <td className="px-2 py-2.5 text-red-400 text-right whitespace-nowrap font-medium">{formatCurrency(delivery)}</td>
                                          <td className="px-2 py-2.5" />
                                          <td className={`px-2 py-2.5 text-right font-semibold whitespace-nowrap ${balance > 0 ? 'text-brand-400' : 'text-green-400'}`}>{formatCurrency(balance)}</td>
                                        </tr>
                                      )
                                    }
                                  } else {
                                    balance += parseFloat(inv.total_amount)
                                    rows.push(
                                      <tr key={`inv-${ei}`} className="border-b border-surface-700/40 hover:bg-surface-700/20">
                                        <td className="px-2 py-2.5 text-slate-400 whitespace-nowrap">{formatDate(e.date)}</td>
                                        <td className="px-2 py-2.5 font-mono text-brand-400 text-[11px] whitespace-nowrap">{inv.invoice_number}</td>
                                        <td className="px-2 py-2.5 text-slate-300 overflow-hidden text-ellipsis whitespace-nowrap">Invoice · <span className="capitalize">{inv.status.replace('_',' ')}</span></td>
                                        <td className="px-2 py-2.5" /><td className="px-2 py-2.5" /><td className="px-2 py-2.5" />
                                        <td className="px-2 py-2.5 text-slate-400 text-[11px] overflow-hidden text-ellipsis whitespace-nowrap">{inv.sold_by || '—'}</td>
                                        <td className="px-2 py-2.5 text-red-400 text-right whitespace-nowrap font-medium">{formatCurrency(parseFloat(inv.total_amount))}</td>
                                        <td className="px-2 py-2.5" />
                                        <td className={`px-2 py-2.5 text-right font-semibold whitespace-nowrap ${balance > 0 ? 'text-brand-400' : 'text-green-400'}`}>{formatCurrency(balance)}</td>
                                      </tr>
                                    )
                                  }
                                  return rows
                                } else if (e.type === 'payment') {
                                  const p = e.data
                                  balance -= parseFloat(p.amount)
                                  return (
                                    <tr key={`pay-${ei}`} className="border-b border-surface-700/40 hover:bg-surface-700/20 bg-emerald-500/[0.03]">
                                      <td className="px-2 py-2.5 text-slate-400 whitespace-nowrap">{formatDate(e.date)}</td>
                                      <td className="px-2 py-2.5 font-mono text-brand-400 text-[11px] whitespace-nowrap">{p.invoice_number || p.reference || '—'}</td>
                                      <td className="px-2 py-2.5 text-green-400 font-medium overflow-hidden text-ellipsis whitespace-nowrap">Payment received</td>
                                      <td className="px-2 py-2.5" /><td className="px-2 py-2.5" />
                                      <td className="px-2 py-2.5 text-slate-300 text-[11px] capitalize">{p.method.replace('_',' ')}</td>
                                      <td className="px-2 py-2.5" />
                                      <td className="px-2 py-2.5" />
                                      <td className="px-2 py-2.5 text-green-400 text-right whitespace-nowrap font-medium">{formatCurrency(parseFloat(p.amount))}</td>
                                      <td className={`px-2 py-2.5 text-right font-semibold whitespace-nowrap ${balance > 0 ? 'text-brand-400' : 'text-green-400'}`}>{formatCurrency(balance)}</td>
                                    </tr>
                                  )
                                } else if (e.type === 'return') {
                                  const r = e.data
                                  balance -= parseFloat(r.amount)
                                  return (
                                    <tr key={`ret-${ei}`} className="border-b border-surface-700/40 hover:bg-surface-700/20 bg-blue-500/[0.03]">
                                      <td className="px-2 py-2.5 text-slate-400 whitespace-nowrap">{formatDate(e.date)}</td>
                                      <td className="px-2 py-2.5 font-mono text-blue-400 text-[11px] whitespace-nowrap">{r.invoice_number || '—'}</td>
                                      <td className="px-2 py-2.5 text-blue-400 overflow-hidden text-ellipsis whitespace-nowrap">Credit Note{r.reason ? ` · ${r.reason}` : ''}</td>
                                      <td className="px-2 py-2.5" /><td className="px-2 py-2.5" /><td className="px-2 py-2.5" /><td className="px-2 py-2.5" />
                                      <td className="px-2 py-2.5" />
                                      <td className="px-2 py-2.5 text-blue-400 text-right whitespace-nowrap font-medium">{formatCurrency(parseFloat(r.amount))}</td>
                                      <td className={`px-2 py-2.5 text-right font-semibold whitespace-nowrap ${balance > 0 ? 'text-brand-400' : 'text-green-400'}`}>{formatCurrency(balance)}</td>
                                    </tr>
                                  )
                                } else {
                                  const d = e.data
                                  balance += parseFloat(d.amount)
                                  return (
                                    <tr key={`dbt-${ei}`} className="border-b border-surface-700/40 hover:bg-surface-700/20 bg-orange-500/[0.03]">
                                      <td className="px-2 py-2.5 text-slate-400 whitespace-nowrap">{formatDate(e.date)}</td>
                                      <td className="px-2 py-2.5 font-mono text-white text-[11px] whitespace-nowrap">{d.reference || '—'}</td>
                                      <td className="px-2 py-2.5 text-slate-300 overflow-hidden text-ellipsis whitespace-nowrap">{d.description || 'Manual Debit'}</td>
                                      <td className="px-2 py-2.5" /><td className="px-2 py-2.5" /><td className="px-2 py-2.5" /><td className="px-2 py-2.5" />
                                      <td className="px-2 py-2.5 text-white text-right whitespace-nowrap font-medium">{formatCurrency(parseFloat(d.amount))}</td>
                                      <td className="px-2 py-2.5" />
                                      <td className={`px-2 py-2.5 text-right font-semibold whitespace-nowrap ${balance > 0 ? 'text-brand-400' : 'text-green-400'}`}>{formatCurrency(balance)}</td>
                                    </tr>
                                  )
                                }
                              })}
                              {/* Grand total row */}
                              <tr className="border-t-2 border-surface-600 bg-surface-800/80">
                                <td colSpan={7} className="px-2 py-3 font-bold text-slate-300 text-right text-xs">Grand Total</td>
                                <td className="px-2 py-3 text-right font-bold text-red-400">{formatCurrency(parseFloat(statementData.summary.total_charged ?? statementData.summary.total_invoiced))}</td>
                                <td className="px-2 py-3 text-right font-bold text-green-400">{formatCurrency(parseFloat(statementData.summary.total_paid))}</td>
                                <td className={`px-2 py-3 text-right font-bold ${parseFloat(statementData.summary.balance_due) > 0 ? 'text-brand-400' : 'text-green-400'}`}>{formatCurrency(parseFloat(statementData.summary.balance_due))}</td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      )
                    })()}
                  </div>
                </>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Record Debit modal */}
      {showDebitModal && selected && (
        <div className="fixed inset-0 z-[70] flex items-center justify-center p-4">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => setShowDebitModal(false)} />
          <div className="relative card w-full max-w-md p-6 space-y-5">
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-lg font-bold text-white">Record Manual Debit</h2>
                <p className="text-xs text-slate-500">{selected.name}</p>
              </div>
              <button onClick={() => setShowDebitModal(false)} className="text-slate-400 hover:text-white"><X size={20} /></button>
            </div>
            <div className="space-y-4">
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Amount *</label>
                <input className="input" placeholder="0.00" value={debitForm.amount}
                  onChange={(e) => setDebitForm({ ...debitForm, amount: e.target.value })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Date *</label>
                <DateInput value={debitForm.debit_date} onChange={(v) => setDebitForm({ ...debitForm, debit_date: v })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Reference</label>
                <input className="input" placeholder="e.g. DEBIT-001" value={debitForm.reference}
                  onChange={(e) => setDebitForm({ ...debitForm, reference: e.target.value })} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Description</label>
                <textarea className="input resize-none" rows={2} placeholder="Reason for debit charge…"
                  value={debitForm.description} onChange={(e) => setDebitForm({ ...debitForm, description: e.target.value })} />
              </div>
            </div>
            <div className="flex gap-3 pt-1">
              <button className="flex-1 py-2.5 rounded-xl border border-surface-600 text-slate-400 hover:text-white hover:border-surface-500 transition-colors text-sm"
                onClick={() => setShowDebitModal(false)}>Cancel</button>
              <button className="flex-1 py-2.5 rounded-xl bg-orange-600 hover:bg-orange-700 text-white font-semibold text-sm disabled:opacity-50 flex items-center justify-center gap-2"
                onClick={handleRecordDebit} disabled={savingDebit}>
                {savingDebit ? <Loader2 size={16} className="animate-spin" /> : <MinusCircle size={16} />}
                {savingDebit ? 'Saving…' : 'Record Debit'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Create modal */}
      {showModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => setShowModal(false)} />
          <div className="relative card w-full max-w-lg p-6 space-y-5">
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-bold text-white">New Customer</h2>
              <button onClick={() => setShowModal(false)} className="text-slate-400 hover:text-white">
                <X size={20} />
              </button>
            </div>

            <div className="grid grid-cols-2 gap-4">
              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Full Name *<FieldTooltip text="The person or business name. This appears on all their invoices and account statements." /></label>
                <input
                  className="input"
                  placeholder="e.g., Aisha Musa"
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                />
              </div>

              <div>
                <label className="text-xs text-slate-400 mb-1 block">Type<FieldTooltip text="Categorise your customer — Retail for individuals, Wholesale for bulk buyers, Corporate for businesses. Helps with filtering and pricing decisions." /></label>
                <select className="input" value={form.customer_type} onChange={(e) => setForm({ ...form, customer_type: e.target.value })}>
                  {CUSTOMER_TYPES.map((t) => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>

              <div>
                <label className="text-xs text-slate-400 mb-1 block">Credit Limit<FieldTooltip text="The maximum amount this customer is allowed to owe you at any time. Set to 0 to block credit sales. The app warns you when they approach this limit." /></label>
                <AmountInput
                  className="input"
                  placeholder="0"
                  value={form.credit_limit}
                  onChange={(v) => setForm({ ...form, credit_limit: v })}
                />
              </div>

              <div>
                <label className="text-xs text-slate-400 mb-1 block">Phone<FieldTooltip text="Customer's phone number. Shown on invoices and useful for follow-ups." /></label>
                <input
                  className="input"
                  placeholder="+234…"
                  value={form.phone}
                  onChange={(e) => setForm({ ...form, phone: e.target.value })}
                />
              </div>

              <div>
                <label className="text-xs text-slate-400 mb-1 block">Email<FieldTooltip text="Customer's email. Used to send invoices and payment links directly from the app." /></label>
                <input
                  type="email"
                  className="input"
                  placeholder="customer@email.com"
                  value={form.email}
                  onChange={(e) => setForm({ ...form, email: e.target.value })}
                />
              </div>

              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Shipping Address<FieldTooltip text="The customer's shipping/delivery address. Printed on invoices and delivery notes." /></label>
                <textarea
                  className="input resize-none"
                  rows={2}
                  placeholder="e.g. 12 Adeola Hopewell St, Victoria Island, Lagos"
                  value={form.address}
                  onChange={(e) => setForm({ ...form, address: e.target.value })}
                />
              </div>

              <div className="col-span-2">
                <label className="text-xs text-slate-400 mb-1 block">Receivable Account<FieldTooltip text="The GL control account this customer's balance posts to. Leave on the organisation default unless this customer should be tracked in its own receivable account." /></label>
                <GLAccountSelect value={form.receivable_account}
                  onChange={(v) => setForm({ ...form, receivable_account: v })} />
              </div>

              <div>
                <label className="text-xs text-slate-400 mb-1 block">Opening Balance<FieldTooltip text="What this customer already owed you before starting to use Audity, if anything. Posts a GL-correct take-on entry." /></label>
                <AmountInput className="input" placeholder="0.00" value={obAmount} onChange={setObAmount} />
              </div>
              <div>
                <label className="text-xs text-slate-400 mb-1 block">Opening Balance As At</label>
                <DateInput value={obDate} onChange={setObDate} />
              </div>
            </div>

            <div className="flex gap-3 pt-1">
              <button className="flex-1 py-2.5 rounded-xl border border-surface-600 text-slate-400 hover:text-white hover:border-surface-500 transition-colors text-sm" onClick={() => setShowModal(false)}>
                Cancel
              </button>
              <button className="btn-primary flex-1 py-2.5 disabled:opacity-50" onClick={handleCreate} disabled={saving}>
                {saving ? 'Saving…' : 'Create Customer'}
              </button>
            </div>
          </div>
        </div>
      )}

      {balanceParty && (
        <AdjustOpeningBalanceModal
          partyName={balanceParty.name}
          partyLabel="Customer"
          currentBalance={parseFloat(balanceParty.outstanding_balance ?? '0') || 0}
          naturalSide="debit"
          onClose={() => setBalanceParty(null)}
          onSave={async (amount, side, asOfDate) => {
            try {
              await customerApi.setOpeningBalance(balanceParty.id, { amount, side, as_of_date: asOfDate })
              toast.success('Opening balance updated')
              bypassNextGets()
              load()
            } catch {
              toast.error('Failed to update opening balance')
              throw new Error('set-opening-balance failed')
            }
          }}
        />
      )}
    </div>
  )
}
