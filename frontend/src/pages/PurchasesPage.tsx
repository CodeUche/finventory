import React, { useEffect, useRef, useState } from 'react'
import { useIsMounted } from '@/hooks/useIsMounted'
import { confirmDialog } from '@/lib/dialog'
import { useDataRefresh } from '@/hooks/useDataRefresh'
import { Link, useSearchParams } from 'react-router-dom'
import { Plus, Search, Truck, X, Loader2, UploadCloud, FileText, Edit2, Trash2, ChevronDown, ChevronRight, Package, PackageCheck, RefreshCw, RotateCcw, Receipt, Info } from 'lucide-react'
import toast from 'react-hot-toast'
import { purchaseApi, purchaseReturnApi, supplierApi, inventoryApi, taxApi, bypassNextGets } from '@/services/api'
import { formatCurrency, formatDate, normalizeAmountStr, stripCommas } from '@/lib/utils'
import AmountInput from '@/components/AmountInput'
import DateInput from '@/components/DateInput'
import type { Product, PurchaseOrder, PurchaseOrderItem } from '@/types'
import YearFilter, { yearToDateParams } from '@/components/YearFilter'
import MonthFilter, { monthToDateParams, type ArchiveMonth } from '@/components/MonthFilter'
import ExportButton from '@/components/ExportButton'
import { FieldTooltip } from '@/components/FieldTooltip'
import { usePagination } from '@/hooks/usePagination'
import Pagination from '@/components/Pagination'
import ReceivedNotInvoicedPanel from '@/components/ReceivedNotInvoicedPanel'
import { noClassRate, productTaxRate } from '@/lib/saleMath'
import { useAuthStore } from '@/store/authStore'

interface Supplier { id: string; name: string; vat_registered?: 'yes' | 'no' | 'unknown' }
interface Warehouse { id: string; name: string }
interface POItem { product_id: string; quantity: string; unit_cost: string; discount_percent: string }

const BLANK_ITEM: POItem = { product_id: '', quantity: '', unit_cost: '', discount_percent: '0' }

const STATUS_COLORS: Record<string, string> = {
  draft: 'badge-slate',
  sent: 'badge-blue',
  partially_received: 'badge-yellow',
  received: 'badge-green',
  closed: 'badge-slate',
  canceled: 'badge-red',
}

const today = new Date().toISOString().split('T')[0]

function inferMime(url: string): string {
  const ext = url.split('?')[0].split('.').pop()?.toLowerCase() ?? ''
  const map: Record<string, string> = {
    jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png',
    gif: 'image/gif', webp: 'image/webp', pdf: 'application/pdf',
  }
  return map[ext] ?? 'application/octet-stream'
}

const DELIVERY_TYPES = [
  { value: 'self_collection', label: 'Self Collection' },
  { value: 'haulage', label: 'Haulage / Courier' },
  { value: 'other', label: 'Other / Custom' },
]

const BLANK = {
  supplier: '',
  warehouse: '',
  order_date: today,
  expected_date: '',
  delivery_type: 'self_collection',
  delivery_notes: '',
  delivery_amount: '',
  notes: '',
}

// Statuses a user may set by editing the order. 'received' and
// 'partially_received' are absent on purpose — those are reached through the
// Receive action, which records the stock movement and the supplier bill
// alongside the status change.
const PO_EDITABLE_STATUSES = ['draft', 'sent', 'closed', 'canceled']

export default function PurchasesPage() {
  const mounted = useIsMounted()
  const [searchParams] = useSearchParams()
  const [orders, setOrders] = useState<PurchaseOrder[]>([])
  const [loading, setLoading] = useState(true)
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [archiveYear, setArchiveYear] = useState<number | null>(null)
  const [archiveMonth, setArchiveMonth] = useState<ArchiveMonth | null>(null)
  const activeDateParams = archiveMonth ? monthToDateParams(archiveMonth) : yearToDateParams(archiveYear)
  const handleYearChange = (y: number | null) => { setArchiveYear(y); if (y !== null) setArchiveMonth(null) }
  const handleMonthChange = (m: ArchiveMonth | null) => { setArchiveMonth(m); if (m !== null) setArchiveYear(null) }

  const [showModal, setShowModal] = useState(false)
  const [suppliers, setSuppliers] = useState<Supplier[]>([])
  const [warehouses, setWarehouses] = useState<Warehouse[]>([])
  const [products, setProducts] = useState<Product[]>([])
  const [taxRates, setTaxRates] = useState<Record<string, number>>({})
  const chargesVat = useAuthStore((s) => s.organisation?.charges_vat) !== false
  const country = useAuthStore((s) => s.organisation?.country)
  const [form, setForm] = useState({ ...BLANK })
  const [items, setItems] = useState<POItem[]>([])
  const [receiptFile, setReceiptFile] = useState<File | null>(null)
  const [saving, setSaving] = useState(false)
  const [dragging, setDragging] = useState(false)
  const fileRef = useRef<HTMLInputElement>(null)

  // Receipt viewer
  const [receiptViewUrl, setReceiptViewUrl] = useState<string | null>(null)
  const [receiptMime, setReceiptMime] = useState<string>('')

  // Expanded rows (show items inline)
  const [expandedRows, setExpandedRows] = useState<Set<string>>(new Set())
  const toggleRow = (id: string) => setExpandedRows((prev) => {
    const next = new Set(prev)
    if (next.has(id)) { next.delete(id) } else { next.add(id) }
    return next
  })

  // Delete PO
  const [deletingId, setDeletingId] = useState<string | null>(null)

  // Convert to Bill (bill the supplier before goods are physically received)
  const [convertingId, setConvertingId] = useState<string | null>(null)
  const [showWorkflowInfo, setShowWorkflowInfo] = useState(false)

  // Purchase return
  const [returnOrder, setReturnOrder] = useState<PurchaseOrder | null>(null)
  const [returnQtys, setReturnQtys] = useState<Record<string, string>>({})
  const [returnReason, setReturnReason] = useState('')
  const [returnMethod, setReturnMethod] = useState<'ap' | 'cash' | 'bank'>('ap')
  const [returnDate, setReturnDate] = useState(today)
  const [returnSaving, setReturnSaving] = useState(false)

  // Receive goods — the only prior path was a notification's "mark fully
  // received" quick-action; this is the first dedicated UI for it, letting a
  // user receive a partial quantity per line with an optional batch/expiry.
  const [receiveOrder, setReceiveOrder] = useState<PurchaseOrder | null>(null)
  const [receiveQtys, setReceiveQtys] = useState<Record<string, string>>({})
  const [receiveBatch, setReceiveBatch] = useState<Record<string, string>>({})
  const [receiveExpiry, setReceiveExpiry] = useState<Record<string, string>>({})
  const [receiveSaving, setReceiveSaving] = useState(false)
  // The day the goods arrived (the receipt entry is dated then). Default today.
  const [receiveDate, setReceiveDate] = useState(new Date().toISOString().split('T')[0])
  const [invoicedTick, setInvoicedTick] = useState(0)

  // Edit PO
  const [editOrder, setEditOrder] = useState<PurchaseOrder | null>(null)
  const [editForm, setEditForm] = useState({ status: '', expected_date: '', notes: '' })
  const [editReceiptFile, setEditReceiptFile] = useState<File | null>(null)
  const [editSaving, setEditSaving] = useState(false)
  const [editDragging, setEditDragging] = useState(false)
  const editFileRef = useRef<HTMLInputElement>(null)

  const load = async () => {
    setLoading(true)
    try {
      const params: Record<string, unknown> = { ...activeDateParams }
      if (search) params.search = search
      if (statusFilter) params.status = statusFilter
      const { data } = await purchaseApi.list({ ...params, page_size: 5000 })
      setOrders(data.results ?? data)
    } catch {
      { if (mounted.current) toast.error('Failed to load purchase orders') }
    } finally {
      setLoading(false)
    }
  }

  const loadSelectData = async () => {
    try {
      const [supRes, whRes, pRes, taxRes] = await Promise.all([
        supplierApi.list(),
        inventoryApi.warehouses(),
        inventoryApi.products({ page_size: 500, is_active: true }),
        // A role without tax access still needs suppliers and products (each carries its rate).
        taxApi.classes({ silentErrors: true }).catch(() => ({ data: [] })),
      ])
      setSuppliers(supRes.data.results ?? supRes.data)
      setWarehouses(whRes.data.results ?? whRes.data)
      setProducts(pRes.data.results ?? pRes.data)
      const taxList = taxRes.data.results ?? taxRes.data
      const rateMap: Record<string, number> = {}
      for (const c of taxList) rateMap[c.id] = parseFloat(c.rate)
      setTaxRates(rateMap)
    } catch { /* ignore */ }
  }

  useEffect(() => { load() }, [search, statusFilter, archiveYear, archiveMonth])
  useDataRefresh(load)

  // Auto-open create modal when navigated from low-stock banner
  useEffect(() => {
    if (searchParams.get('create') === '1') {
      openModal()
    }
  }, [])

  const openModal = () => {
    setForm({ ...BLANK })
    setItems([])
    setReceiptFile(null)
    setShowModal(true)
    if (suppliers.length === 0) loadSelectData()
  }

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault()
    setDragging(false)
    const file = e.dataTransfer.files?.[0]
    if (file) setReceiptFile(file)
  }

  const addItem = () => setItems((prev) => [...prev, { ...BLANK_ITEM }])
  const removeItem = (i: number) => setItems((prev) => prev.filter((_, idx) => idx !== i))
  const updateItem = (i: number, field: keyof POItem, value: string) =>
    setItems((prev) => prev.map((item, idx) => {
      if (idx !== i) return item
      const updated = { ...item, [field]: value }
      if (field === 'product_id' && value) {
        const product = products.find((p) => p.id === value)
        if (product) updated.unit_cost = normalizeAmountStr(String(product.cost_price))
      }
      return updated
    }))
  const poSubtotal = items.reduce((sum, item) => {
    return sum + (parseFloat(item.quantity) || 0) * (parseFloat(stripCommas(item.unit_cost)) || 0)
  }, 0)
  const isInclusive = (item: POItem) => products.find((p) => p.id === item.product_id)?.tax_type === 'inclusive'
  const itemVat = (item: POItem) => {
    const product = products.find((p) => p.id === item.product_id)
    if (!product) return 0
    // A supplier who is not VAT registered cannot charge VAT (the server does the same).
    if (suppliers.find((s) => s.id === form.supplier)?.vat_registered === 'no') return 0
    const rate = productTaxRate(product, taxRates, chargesVat, noClassRate(country))
    const gross = (parseFloat(item.quantity) || 0) * (parseFloat(stripCommas(item.unit_cost)) || 0)
    const afterDiscount = gross - (gross * (parseFloat(item.discount_percent) || 0)) / 100
    // A price that already contains VAT has it taken out, not added (as the server does).
    return (afterDiscount * rate) / (isInclusive(item) ? 100 + rate : 100)
  }
  const poDiscountTotal = items.reduce((sum, item) => {
    const gross = (parseFloat(item.quantity) || 0) * (parseFloat(stripCommas(item.unit_cost)) || 0)
    return sum + (gross * (parseFloat(item.discount_percent) || 0)) / 100
  }, 0)
  const poVatTotal = items.reduce((sum, item) => sum + itemVat(item), 0)
  const poDeliveryAmount = parseFloat(stripCommas(form.delivery_amount)) || 0
  const poVatInside = items.reduce((sum, item) => sum + (isInclusive(item) ? itemVat(item) : 0), 0)
  const poGrandTotal = poSubtotal - poDiscountTotal + poVatTotal - poVatInside + poDeliveryAmount

  const handleCreate = async () => {
    if (!form.warehouse) { toast.error('Select a warehouse'); return }
    setSaving(true)
    try {
      const validItems = items
        .filter((i) => i.product_id && parseFloat(i.quantity) > 0 && parseFloat(stripCommas(i.unit_cost)) > 0)
        .map((i) => ({
          product: i.product_id,
          quantity_ordered: parseFloat(i.quantity),
          unit_cost: parseFloat(stripCommas(i.unit_cost)),
          discount_percent: parseFloat(i.discount_percent) || 0,
        }))
      const payload: Record<string, unknown> = {
        supplier: form.supplier || null,
        warehouse: form.warehouse,
        order_date: form.order_date,
        delivery_type: form.delivery_type,
        delivery_notes: form.delivery_notes,
        delivery_amount: (parseFloat(stripCommas(form.delivery_amount)) || 0).toFixed(4),
        notes: form.notes,
        items: validItems,
      }
      if (form.expected_date) payload.expected_date = form.expected_date
      const { data: created } = await purchaseApi.create(payload)
      if (receiptFile) {
        await purchaseApi.uploadReceipt(created.id, receiptFile)
      }
      toast.success('Purchase order created')
      setShowModal(false)
      // Fresh-cache gate confirmed live to sometimes leave the list stale right
      // after a create — force the next read to hit the network.
      bypassNextGets()
      load()
    } catch (err: any) {
      const msg = err?.response?.data?.error?.message
        || err?.response?.data?.detail
        || 'Failed to create purchase order'
      toast.error(msg)
    } finally {
      setSaving(false)
    }
  }

  const viewReceipt = async (url: string) => {
    try {
      const { fetch: tauriFetch } = await import('@tauri-apps/plugin-http')
      const resp = await tauriFetch(url)
      // Extract MIME type from response headers so the blob is typed correctly
      const ct: string = (resp.headers as any)?.get?.('content-type')
        ?? (resp.headers as any)?.['content-type']
        ?? ''
      const mimeType = ct.split(';')[0].trim() || inferMime(url)
      const raw = await resp.blob()
      const typed = new Blob([raw], { type: mimeType })
      setReceiptMime(mimeType)
      setReceiptViewUrl(URL.createObjectURL(typed))
    } catch {
      window.open(url, '_blank')
    }
  }

  const closeReceiptViewer = () => {
    if (receiptViewUrl) URL.revokeObjectURL(receiptViewUrl)
    setReceiptViewUrl(null)
    setReceiptMime('')
  }

  const handleDelete = async (id: string) => {
    if (!(await confirmDialog('Delete this purchase order? This cannot be undone.'))) return
    setDeletingId(id)
    try {
      await purchaseApi.delete(id)
      toast.success('Purchase order deleted')
      setOrders((prev) => prev.filter((o) => o.id !== id))
    } catch (err: any) {
      const msg = err?.response?.data?.error?.message
        || err?.response?.data?.detail
        || 'Failed to delete purchase order'
      toast.error(msg)
    } finally {
      setDeletingId(null)
    }
  }

  const handleConvertToBill = async (o: PurchaseOrder) => {
    if (!(await confirmDialog(
      `Bill ${o.supplier_name} for the full value of ${o.po_number} (${formatCurrency(o.total_amount)}) now, before any goods are received?`
    ))) return
    setConvertingId(o.id)
    try {
      await purchaseApi.convertToBill(o.id)
      toast.success('Converted to bill')
      bypassNextGets()
      load()
    } catch (err: any) {
      const apiErr = err?.response?.data?.error
      toast.error(typeof apiErr === 'string' ? apiErr : (apiErr?.message ?? 'Failed to convert to bill'))
    } finally {
      setConvertingId(null)
    }
  }

  const openReturnModal = (o: PurchaseOrder) => {
    setReturnOrder(o)
    setReturnQtys({})
    setReturnReason('')
    setReturnMethod('ap')
    setReturnDate(today)
  }

  const returnableItems = (o: PurchaseOrder) =>
    (o.items ?? []).filter((i) => (parseFloat(i.quantity_received) || 0) > 0)

  const handleReturnSubmit = async () => {
    if (!returnOrder) return
    const items = Object.entries(returnQtys)
      .filter(([, qty]) => parseFloat(qty) > 0)
      .map(([itemId, qty]) => {
        const line = (returnOrder.items ?? []).find((i) => i.id === itemId)
        return { product_id: line?.product, quantity: parseFloat(qty) }
      })
      .filter((i) => i.product_id)
    if (items.length === 0) { toast.error('Enter a return quantity for at least one item'); return }
    setReturnSaving(true)
    try {
      await purchaseReturnApi.create({
        purchase_order: returnOrder.id,
        items,
        reason: returnReason,
        refund_method: returnMethod,
        return_date: returnDate,
      })
      toast.success('Purchase return processed')
      setReturnOrder(null)
      bypassNextGets()
      load()
    } catch (err: any) {
      const msg = err?.response?.data?.error ?? 'Failed to process return'
      toast.error(typeof msg === 'string' ? msg : 'Failed to process return')
    } finally {
      setReturnSaving(false)
    }
  }

  const openReceiveModal = (o: PurchaseOrder) => {
    setReceiveOrder(o)
    setReceiveQtys({})
    setReceiveBatch({})
    setReceiveExpiry({})
  }

  const outstandingItems = (o: PurchaseOrder) =>
    (o.items ?? []).filter((i) => (parseFloat(i.quantity_ordered) || 0) - (parseFloat(i.quantity_received) || 0) > 0)

  const handleReceiveSubmit = async () => {
    if (!receiveOrder) return
    const items = Object.entries(receiveQtys)
      .filter(([, qty]) => parseFloat(qty) > 0)
      .map(([itemId, qty]) => ({
        item_id: itemId,
        quantity_received: parseFloat(qty),
        ...(receiveBatch[itemId] ? { batch_number: receiveBatch[itemId] } : {}),
        ...(receiveExpiry[itemId] ? { expiry_date: receiveExpiry[itemId] } : {}),
      }))
    if (items.length === 0) { toast.error('Enter a quantity to receive for at least one item'); return }
    setReceiveSaving(true)
    try {
      await purchaseApi.receive(receiveOrder.id, items, receiveDate)
      toast.success('Goods received. Record the supplier invoice when it arrives.')
      setReceiveOrder(null)
      setInvoicedTick((n) => n + 1)
      bypassNextGets()
      load()
    } catch (err: any) {
      const msg = err?.response?.data?.error ?? 'Failed to record receipt'
      toast.error(typeof msg === 'string' ? msg : 'Failed to record receipt')
    } finally {
      setReceiveSaving(false)
    }
  }

  const handleRemoveReceipt = async () => {
    if (!editOrder) return
    if (!(await confirmDialog('Remove the attached receipt?'))) return
    try {
      await purchaseApi.removeReceipt(editOrder.id)
      setEditOrder({ ...editOrder, receipt: null })
      toast.success('Receipt removed')
    } catch {
      toast.error('Failed to remove receipt')
    }
  }

  const openEditOrder = (order: PurchaseOrder) => {
    setEditOrder(order)
    setEditForm({
      status: order.status,
      expected_date: order.expected_date ?? '',
      notes: order.notes ?? '',
    })
    setEditReceiptFile(null)
  }

  const handleEditSave = async () => {
    if (!editOrder) return
    setEditSaving(true)
    try {
      const payload: Record<string, unknown> = {
        status: editForm.status,
        notes: editForm.notes,
      }
      if (editForm.expected_date) payload.expected_date = editForm.expected_date
      await purchaseApi.patch(editOrder.id, payload)
      if (editReceiptFile) {
        await purchaseApi.uploadReceipt(editOrder.id, editReceiptFile)
      }
      toast.success('Purchase order updated')
      setEditOrder(null)
      load()
    } catch (err: any) {
      const msg = err?.response?.data?.error?.message
        || err?.response?.data?.detail
        || 'Failed to update purchase order'
      toast.error(msg)
    } finally {
      setEditSaving(false)
    }
  }

  const upd = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) =>
    setForm((f) => ({ ...f, [k]: e.target.value }))

  const { page, setPage, pageSize, setPageSize, totalPages, paged, total } = usePagination(orders)

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">Purchase Orders</h1>
          <p className="text-slate-400 text-sm">({total}) Purchase Orders</p>
        </div>
        <div className="flex items-center gap-2 sm:ml-auto">
          <button onClick={() => setShowWorkflowInfo(true)} className="btn-ghost p-2 text-slate-400 hover:text-white" title="What's the difference between a PO, a Bill and a Receipt?">
            <Info size={16} />
          </button>
          <button onClick={() => { bypassNextGets(); load() }} disabled={loading} className="btn-ghost p-2 text-slate-400 hover:text-white" title="Refresh">
            <RefreshCw size={16} className={loading ? 'animate-spin' : ''} />
          </button>
          <button className="btn-primary" onClick={openModal}>
            <Plus size={16} /> New Purchase Order
          </button>
        </div>
      </div>

      <ReceivedNotInvoicedPanel refreshKey={invoicedTick} onChanged={() => { bypassNextGets(); load() }} />

      {/* Filters */}
      <div className="flex flex-col sm:flex-row sm:flex-wrap sm:items-center gap-3">
        <div className="ds-proc-search relative flex-1 min-w-[240px] max-w-sm">
          <Search size={16} className="absolute left-3.5 top-1/2 -translate-y-1/2 text-slate-500" />
          <input className="input pl-9" aria-label="Search purchase orders" placeholder="Search PO number…" value={search} onChange={(e) => setSearch(e.target.value)} />
        </div>
        <select className="input max-w-xs" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
          <option value="">All statuses</option>
          {['draft', 'sent', 'partially_received', 'received', 'closed', 'canceled'].map((s) => (
            <option key={s} value={s}>{s.replace('_', ' ')}</option>
          ))}
        </select>
        <YearFilter selectedYear={archiveYear} onChange={handleYearChange} />
        <MonthFilter selectedMonth={archiveMonth} onChange={handleMonthChange} />
        <ExportButton endpoint="/purchases/" filename="purchase_orders" params={activeDateParams} />
      </div>

      {/* Table */}
      <div className="card p-0 overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-surface-700">
                {['PO Number', 'Supplier', 'Location', 'Order Date', 'Expected', 'Total', 'Status', 'Actions'].map((h) => (
                  <th key={h} className="px-5 py-3.5 text-left text-xs font-semibold text-slate-400 uppercase tracking-wider">{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {loading ? (
                Array.from({ length: 5 }).map((_, i) => (
                  <tr key={i} className="table-row">
                    {Array.from({ length: 8 }).map((_, j) => (
                      <td key={j} className="px-5 py-3.5"><div className="h-4 bg-surface-700 rounded animate-pulse w-20" /></td>
                    ))}
                  </tr>
                ))
              ) : total === 0 ? (
                <tr><td colSpan={8} className="p-4">
                  <div className="ds-empty">
                    <Truck size={32} aria-hidden="true" />
                    <p>No Purchase Orders Yet</p>
                  </div>
                </td></tr>
              ) : (
                paged.map((o) => (
                  <React.Fragment key={o.id}>
                  <tr className="table-row">
                    <td className="px-5 py-3.5">
                      <div className="flex items-center gap-2">
                        <button onClick={() => toggleRow(o.id)} className="text-slate-500 hover:text-slate-300 transition-colors">
                          {expandedRows.has(o.id) ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                        </button>
                        <span className="font-mono text-brand-400 text-xs font-medium">{o.po_number}</span>
                      </div>
                    </td>
                    <td className="px-5 py-3.5 text-white">{o.supplier_name}</td>
                    <td className="px-5 py-3.5 text-slate-300">{o.warehouse_name ?? '—'}</td>
                    <td className="px-5 py-3.5 text-slate-400">{formatDate(o.order_date)}</td>
                    <td className="px-5 py-3.5">
                      {o.expected_date ? (() => {
                        const diff = Math.ceil((new Date(o.expected_date).getTime() - Date.now()) / 86400000)
                        return (
                          <div>
                            <span className="text-slate-400">{formatDate(o.expected_date)}</span>
                            {diff < 0 && !['received','closed','canceled'].includes(o.status) && (
                              <span className="block text-xs text-red-400 font-medium">{Math.abs(diff)}d overdue</span>
                            )}
                            {diff === 0 && !['received','closed','canceled'].includes(o.status) && (
                              <span className="block text-xs text-amber-400 font-medium">Due today</span>
                            )}
                            {diff > 0 && diff <= 7 && !['received','closed','canceled'].includes(o.status) && (
                              <span className="block text-xs text-amber-400">In {diff}d</span>
                            )}
                          </div>
                        )
                      })() : <span className="text-slate-500">—</span>}
                    </td>
                    <td className="px-5 py-3.5 font-semibold text-white">{formatCurrency(o.total_amount)}</td>
                    <td className="px-5 py-3.5">
                      <span className={STATUS_COLORS[o.status] ?? 'badge-slate'}>{o.status.replace('_', ' ')}</span>
                      {o.bill_id && (
                        <Link
                          to="/bills"
                          className="block mt-1 text-[11px] font-mono text-brand-400 hover:underline"
                          title={o.billed_before_receipt ? 'Billed before goods were received' : 'Supplier invoice recorded against the goods received'}
                        >
                          {o.bill_number}
                        </Link>
                      )}
                    </td>
                    <td className="px-5 py-3.5">
                      <div className="flex items-center gap-3">
                        {!['received', 'closed', 'canceled'].includes(o.status) && (
                          <button
                            onClick={() => openReceiveModal(o)}
                            className="text-slate-400 hover:text-emerald-400 transition-colors"
                            title="Receive goods"
                          >
                            <PackageCheck size={14} />
                          </button>
                        )}
                        {!['received', 'closed', 'canceled'].includes(o.status) && !o.bill_id && (
                          <button
                            onClick={() => handleConvertToBill(o)}
                            disabled={convertingId === o.id}
                            className="text-slate-400 hover:text-brand-400 transition-colors disabled:opacity-50"
                            title="Convert to Bill — the supplier invoice arrived before the goods"
                          >
                            {convertingId === o.id ? <Loader2 size={14} className="animate-spin" /> : <Receipt size={14} />}
                          </button>
                        )}
                        {(o.status === 'received' || o.status === 'partially_received') && (
                          <button
                            onClick={() => openReturnModal(o)}
                            className="text-slate-400 hover:text-brand-400 transition-colors"
                            title="Return goods to supplier" aria-label="Return goods to supplier"
                          >
                            <RotateCcw size={14} />
                          </button>
                        )}
                        <button
                          onClick={() => openEditOrder(o)}
                          className="text-slate-400 hover:text-white transition-colors"
                          title="Edit PO"
                        >
                          <Edit2 size={14} />
                        </button>
                        <button
                          onClick={() => handleDelete(o.id)}
                          disabled={deletingId === o.id}
                          className="text-slate-500 hover:text-red-400 transition-colors disabled:opacity-40"
                          title="Delete PO"
                        >
                          {deletingId === o.id ? <Loader2 size={14} className="animate-spin" /> : <Trash2 size={14} />}
                        </button>
                        {o.receipt ? (
                          <button
                            onClick={() => viewReceipt(o.receipt!)}
                            className="flex items-center gap-1 text-xs text-brand-400 hover:text-brand-300 font-medium transition-colors"
                            title="View receipt"
                          >
                            <FileText size={13} /> View
                          </button>
                        ) : (
                          <span className="text-slate-600 text-xs">—</span>
                        )}
                      </div>
                    </td>
                  </tr>
                  {expandedRows.has(o.id) && o.items && o.items.length > 0 && (
                    <tr key={`${o.id}-items`} className="bg-surface-800/60">
                      <td colSpan={8} className="px-8 py-3 border-b border-surface-700/50">
                        <div className="flex items-center gap-2 mb-2">
                          <Package size={12} className="text-slate-500" />
                          <span className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Items on this order</span>
                        </div>
                        <div className="grid gap-1.5">
                          {o.items.map((item: PurchaseOrderItem) => {
                            const remaining = parseFloat(item.quantity_ordered) - parseFloat(item.quantity_received ?? '0')
                            return (
                              <div key={item.id} className="flex items-center justify-between text-xs py-1.5 px-3 bg-surface-700/40 rounded-lg">
                                <span className="text-slate-200 font-medium">{item.product_name}</span>
                                <div className="flex items-center gap-4 text-slate-400">
                                  <span>Ordered: <span className="text-white font-medium">{item.quantity_ordered}</span></span>
                                  <span>Received: <span className={parseFloat(item.quantity_received) > 0 ? 'text-emerald-400 font-medium' : 'text-slate-500'}>{item.quantity_received ?? 0}</span></span>
                                  {remaining > 0 && (
                                    <span className="text-blue-400 font-medium">Pending: {remaining}</span>
                                  )}
                                  {item.is_fully_received && (
                                    <span className="text-emerald-400 font-medium">✓ Complete</span>
                                  )}
                                  <span className="text-slate-500">{formatCurrency(item.unit_cost)} / unit</span>
                                </div>
                              </div>
                            )
                          })}
                        </div>
                      </td>
                    </tr>
                  )}
                  </React.Fragment>
                ))
              )}
            </tbody>
          </table>
        </div>
        <Pagination page={page} totalPages={totalPages} pageSize={pageSize} total={total} onPage={setPage} onPageSize={setPageSize} />
      </div>

      {/* Receipt viewer modal */}
      {receiptViewUrl && (
        <div className="fixed inset-0 z-50 flex flex-col bg-black/95">
          <div className="flex items-center justify-between px-6 py-3 border-b border-surface-700 bg-surface-800 shrink-0">
            <h2 className="font-semibold text-white text-sm">Receipt / Invoice</h2>
            <button onClick={closeReceiptViewer} className="btn-ghost p-1.5"><X size={18} /></button>
          </div>
          {receiptMime.startsWith('image/') ? (
            <div className="flex-1 flex items-center justify-center overflow-auto p-4">
              <img
                src={receiptViewUrl}
                alt="Receipt"
                className="max-w-full max-h-full object-contain rounded"
              />
            </div>
          ) : (
            <iframe
              src={receiptViewUrl}
              className="flex-1 w-full border-0"
              title="Receipt"
            />
          )}
        </div>
      )}

      {/* Edit PO modal */}
      {editOrder && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm">
          <div className="bg-surface-800 border border-surface-700 rounded-2xl w-full max-w-lg shadow-2xl animate-slide-up max-h-[90vh] overflow-y-auto">
            <div className="flex items-center justify-between p-6 border-b border-surface-700">
              <div>
                <h2 className="font-semibold text-white text-lg">Edit Purchase Order</h2>
                <p className="text-xs text-slate-400 mt-0.5 font-mono">{editOrder.po_number}</p>
              </div>
              <button onClick={() => setEditOrder(null)} className="btn-ghost p-1.5"><X size={18} /></button>
            </div>
            <div className="p-6 space-y-4">
              <div>
                <label className="label">Status</label>
                <select
                  className="input"
                  value={editForm.status}
                  onChange={(e) => setEditForm((f) => ({ ...f, status: e.target.value }))}
                >
                  {(() => {
                    // 'received' and 'partially_received' are deliberately not
                    // offered: goods receipt is recorded through the Receive
                    // action, which moves stock and raises the supplier bill at
                    // the same time. Setting the status here would claim the
                    // goods arrived without any of that happening, so the API
                    // refuses it — no point offering an action we reject.
                    const options = PO_EDITABLE_STATUSES.includes(editForm.status)
                      ? PO_EDITABLE_STATUSES
                      : [editForm.status, ...PO_EDITABLE_STATUSES]
                    return options.map((s) => {
                      const locked = !PO_EDITABLE_STATUSES.includes(s)
                      return (
                        <option key={s} value={s} disabled={locked}>
                          {s.replace('_', ' ')}{locked ? ' — set by receiving' : ''}
                        </option>
                      )
                    })
                  })()}
                </select>
              </div>
              <div>
                <label className="label">Expected Delivery <FieldTooltip text="When you expect the goods to arrive. Helps you plan stock levels and production schedules." /></label>
                <DateInput value={editForm.expected_date} onChange={(v) => setEditForm((f) => ({ ...f, expected_date: v }))} />
              </div>
              <div>
                <label className="label">Notes <FieldTooltip text="Any special instructions for this order — e.g. delivery terms, packaging requirements, or contact details." /></label>
                <textarea
                  className="input resize-none" rows={3}
                  value={editForm.notes}
                  onChange={(e) => setEditForm((f) => ({ ...f, notes: e.target.value }))}
                  placeholder="Optional notes…"
                />
              </div>

              {/* Replace receipt */}
              <div>
                <label className="label">
                  {editOrder.receipt ? 'Replace Receipt / Invoice' : 'Attach Receipt / Invoice'}
                </label>
                <div
                  onDragOver={(e) => { e.preventDefault(); setEditDragging(true) }}
                  onDragLeave={() => setEditDragging(false)}
                  onDrop={(e) => {
                    e.preventDefault()
                    setEditDragging(false)
                    const file = e.dataTransfer.files?.[0]
                    if (file) setEditReceiptFile(file)
                  }}
                  onClick={() => editFileRef.current?.click()}
                  className={`border-2 border-dashed rounded-xl p-5 text-center cursor-pointer transition-colors ${
                    editDragging ? 'border-brand-500 bg-brand-500/5' : 'border-surface-600 hover:border-surface-500'
                  }`}
                >
                  {editReceiptFile ? (
                    <div className="flex items-center justify-center gap-2 text-sm text-emerald-400">
                      <FileText size={16} />
                      <span>{editReceiptFile.name}</span>
                      <button
                        className="text-slate-400 hover:text-red-400 ml-2"
                        onClick={(e) => { e.stopPropagation(); setEditReceiptFile(null) }}
                      >
                        <X size={14} />
                      </button>
                    </div>
                  ) : editOrder.receipt ? (
                    <div className="text-slate-400 text-sm">
                      <FileText size={20} className="mx-auto mb-1" />
                      <p>Receipt attached — drop a new file to replace</p>
                      <button
                        type="button"
                        onClick={(e) => { e.stopPropagation(); handleRemoveReceipt() }}
                        className="mt-2 text-xs text-red-400 hover:text-red-300 flex items-center gap-1 mx-auto"
                      >
                        <Trash2 size={12} /> Remove receipt
                      </button>
                    </div>
                  ) : (
                    <div className="text-slate-500">
                      <UploadCloud size={24} className="mx-auto mb-2" />
                      <p className="text-sm">Drop a file here or click to browse</p>
                      <p className="text-xs mt-1">PDF, PNG, JPG accepted</p>
                    </div>
                  )}
                  <input
                    ref={editFileRef} type="file" accept=".pdf,image/*" className="hidden"
                    onChange={(e) => { const f = e.target.files?.[0]; if (f) setEditReceiptFile(f) }}
                  />
                </div>
              </div>

              <div className="flex gap-3 pt-2">
                <button type="button" onClick={() => setEditOrder(null)} className="btn-secondary flex-1 justify-center">Cancel</button>
                <button type="button" onClick={handleEditSave} disabled={editSaving} className="btn-primary flex-1 justify-center">
                  {editSaving ? <Loader2 size={16} className="animate-spin" /> : 'Save Changes'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Create PO modal */}
      {showModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm">
          <div className="bg-surface-800 border border-surface-700 rounded-2xl w-full max-w-2xl shadow-2xl animate-slide-up max-h-[90vh] overflow-y-auto">
            <div className="flex items-center justify-between p-6 border-b border-surface-700">
              <h2 className="font-semibold text-white text-lg">New Purchase Order</h2>
              <button onClick={() => setShowModal(false)} className="btn-ghost p-1.5"><X size={18} /></button>
            </div>

            <div className="p-6 space-y-4">
              <div className="grid grid-cols-2 gap-4">
                <div className="col-span-2">
                  <label className="label">Supplier <FieldTooltip text="The company you are buying from. Must be added to your suppliers list first." /></label>
                  <select className="input" value={form.supplier} onChange={upd('supplier')}>
                    <option value="">Walk-in / No supplier</option>
                    {suppliers.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
                  </select>
                </div>
                <div className="col-span-2">
                  <label className="label">Location * <FieldTooltip text="Where the ordered goods will be delivered and stored. Important for tracking stock at the right location." /></label>
                  <select className="input" value={form.warehouse} onChange={upd('warehouse')}>
                    <option value="">— Select location —</option>
                    {warehouses.map((w) => <option key={w.id} value={w.id}>{w.name}</option>)}
                  </select>
                </div>
                <div>
                  <label className="label">Order Date <FieldTooltip text="The date you placed this purchase order. Used to track how long orders take to arrive." /></label>
                  <DateInput value={form.order_date} onChange={(v) => setForm((f) => ({ ...f, order_date: v }))} />
                </div>
                <div>
                  <label className="label">Expected Delivery <FieldTooltip text="When you expect the goods to arrive. Helps you plan stock levels and production schedules." /></label>
                  <DateInput value={form.expected_date} onChange={(v) => setForm((f) => ({ ...f, expected_date: v }))} />
                </div>
                <div>
                  <label className="label">Delivery Type</label>
                  <select className="input" value={form.delivery_type} onChange={upd('delivery_type')}>
                    {DELIVERY_TYPES.map((d) => (
                      <option key={d.value} value={d.value}>{d.label}</option>
                    ))}
                  </select>
                </div>
                {(form.delivery_type === 'haulage' || form.delivery_type === 'other') && (
                  <div>
                    <label className="label">Delivery Details</label>
                    <input className="input" placeholder="e.g. courier name, tracking, address…"
                      value={form.delivery_notes}
                      onChange={(e) => setForm((f) => ({ ...f, delivery_notes: e.target.value }))} />
                  </div>
                )}
                <div>
                  <label className="label">Delivery / Shipping Cost <FieldTooltip text="Optional freight or courier charge for this order, added on top of the line-item subtotal." /></label>
                  <AmountInput className="input" placeholder="0.00" value={form.delivery_amount}
                    onChange={(v) => setForm((f) => ({ ...f, delivery_amount: v }))} />
                </div>
                <div className="col-span-2">
                  <label className="label">Notes <FieldTooltip text="Any special instructions for this order — e.g. delivery terms, packaging requirements, or contact details." /></label>
                  <textarea className="input resize-none" rows={2} value={form.notes}
                    onChange={(e) => setForm((f) => ({ ...f, notes: e.target.value }))} placeholder="Optional notes…" />
                </div>
              </div>

              {/* Line items */}
              <div>
                <div className="flex items-center justify-between mb-2">
                  <label className="label mb-0">Line Items</label>
                  <button type="button" onClick={addItem}
                    className="flex items-center gap-1 text-xs text-brand-400 hover:text-brand-300 font-medium transition-colors">
                    <Plus size={13} /> Add Item
                  </button>
                </div>
                {items.length === 0 ? (
                  <p className="text-xs text-slate-500 italic py-2">No items yet — click "Add Item" to begin.</p>
                ) : (
                  <div className="space-y-2">
                    <div className="grid grid-cols-[1fr_56px_88px_60px_76px_76px_20px] gap-2 px-1 text-xs font-semibold text-slate-500 uppercase tracking-wider">
                      <span>Product</span><span>Qty</span><span>Unit Cost</span><span>Disc %</span><span>VAT</span><span>Total</span><span />
                    </div>
                    {items.map((item, idx) => {
                      const gross = (parseFloat(item.quantity) || 0) * (parseFloat(stripCommas(item.unit_cost)) || 0)
                      const discount = (gross * (parseFloat(item.discount_percent) || 0)) / 100
                      const vat = itemVat(item)
                      const lineTotal = gross - discount + (isInclusive(item) ? 0 : vat)
                      return (
                        <div key={idx} className="grid grid-cols-[1fr_56px_88px_60px_76px_76px_20px] gap-2 items-center">
                          <select
                            className="input text-xs py-1.5"
                            value={item.product_id}
                            onChange={(e) => updateItem(idx, 'product_id', e.target.value)}
                          >
                            <option value="">— product —</option>
                            {products.map((p) => (
                              <option key={p.id} value={p.id}>{p.name} ({p.sku})</option>
                            ))}
                          </select>
                          <input
                            type="number" min="0" step="0.01" placeholder="0"
                            className="input text-xs py-1.5"
                            value={item.quantity}
                            onChange={(e) => updateItem(idx, 'quantity', e.target.value)}
                          />
                          <AmountInput
                            placeholder="0.00"
                            className="input text-xs py-1.5"
                            value={item.unit_cost}
                            onChange={(v) => updateItem(idx, 'unit_cost', v)}
                          />
                          <input
                            type="number" min="0" max="100" step="0.01" placeholder="0"
                            className="input text-xs py-1.5"
                            value={item.discount_percent}
                            onChange={(e) => updateItem(idx, 'discount_percent', e.target.value)}
                          />
                          <span className="text-xs text-slate-400 font-mono truncate" title={vat > 0 ? `${formatCurrency(String(vat))} input VAT` : 'Not taxable'}>
                            {vat > 0 ? formatCurrency(String(vat)) : '—'}
                          </span>
                          <span className="text-xs text-slate-300 font-mono truncate">
                            {lineTotal > 0 ? formatCurrency(String(lineTotal)) : '—'}
                          </span>
                          <button type="button" onClick={() => removeItem(idx)}
                            className="text-slate-600 hover:text-red-400 transition-colors">
                            <X size={13} />
                          </button>
                        </div>
                      )
                    })}
                    <div className="flex justify-end pt-2 border-t border-surface-700">
                      <div className="text-right space-y-1">
                        <div className="flex justify-between gap-6 text-xs text-slate-400">
                          <span>Subtotal</span><span>{formatCurrency(String(poSubtotal))}</span>
                        </div>
                        {poDiscountTotal > 0 && (
                          <div className="flex justify-between gap-6 text-xs text-amber-400">
                            <span>Discount</span><span>− {formatCurrency(String(poDiscountTotal))}</span>
                          </div>
                        )}
                        {poVatTotal - poVatInside > 0 && (
                          <div className="flex justify-between gap-6 text-xs text-blue-400">
                            <span>VAT</span><span>+ {formatCurrency(String(poVatTotal - poVatInside))}</span>
                          </div>
                        )}
                        {poDeliveryAmount > 0 && (
                          <div className="flex justify-between gap-6 text-xs text-slate-400">
                            <span>Delivery / Shipping</span><span>+ {formatCurrency(String(poDeliveryAmount))}</span>
                          </div>
                        )}
                        <div className="flex justify-between gap-6 text-sm font-bold text-white pt-1 border-t border-surface-700">
                          <span>Total</span><span>{formatCurrency(String(poGrandTotal))}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {/* Receipt upload */}
              <div>
                <label className="label">Receipt / Invoice (optional)</label>
                <div
                  onDragOver={(e) => { e.preventDefault(); setDragging(true) }}
                  onDragLeave={() => setDragging(false)}
                  onDrop={handleDrop}
                  onClick={() => fileRef.current?.click()}
                  className={`border-2 border-dashed rounded-xl p-6 text-center cursor-pointer transition-colors ${
                    dragging ? 'border-brand-500 bg-brand-500/5' : 'border-surface-600 hover:border-surface-500'
                  }`}
                >
                  {receiptFile ? (
                    <div className="flex items-center justify-center gap-2 text-sm text-emerald-400">
                      <FileText size={16} />
                      <span>{receiptFile.name}</span>
                      <button className="text-slate-400 hover:text-red-400 ml-2" onClick={(e) => { e.stopPropagation(); setReceiptFile(null) }}>
                        <X size={14} />
                      </button>
                    </div>
                  ) : (
                    <div className="text-slate-500">
                      <UploadCloud size={24} className="mx-auto mb-2" />
                      <p className="text-sm">Drop a file here or click to browse</p>
                      <p className="text-xs mt-1">PDF, PNG, JPG accepted</p>
                    </div>
                  )}
                  <input ref={fileRef} type="file" accept=".pdf,image/*" className="hidden"
                    onChange={(e) => { const f = e.target.files?.[0]; if (f) setReceiptFile(f) }} />
                </div>
              </div>

              <div className="flex gap-3 pt-2">
                <button type="button" onClick={() => setShowModal(false)} className="btn-secondary flex-1 justify-center">Cancel</button>
                <button type="button" onClick={handleCreate} disabled={saving} className="btn-primary flex-1 justify-center">
                  {saving ? <Loader2 size={16} className="animate-spin" /> : 'Create PO'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Receive Goods modal */}
      {receiveOrder && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm">
          <div className="bg-surface-800 border border-surface-700 rounded-2xl w-full max-w-2xl shadow-2xl animate-slide-up max-h-[90vh] overflow-y-auto">
            <div className="flex items-center justify-between p-6 border-b border-surface-700">
              <div>
                <h2 className="font-semibold text-white text-lg">Receive Goods</h2>
                <p className="text-slate-400 text-sm">{receiveOrder.po_number} · {receiveOrder.supplier_name}</p>
                <div className="mt-2 flex items-center gap-2 text-xs text-slate-400">
                  <span>Goods arrived on</span>
                  <div className="w-40"><DateInput value={receiveDate} onChange={setReceiveDate} /></div>
                </div>
                <p className="text-[11px] text-slate-500 mt-1">No VAT is booked until the supplier's invoice is recorded.</p>
              </div>
              <button onClick={() => setReceiveOrder(null)} className="btn-ghost p-1.5"><X size={18} /></button>
            </div>
            <div className="p-6 space-y-4">
              {outstandingItems(receiveOrder).length === 0 ? (
                <p className="text-sm text-slate-500">Everything on this order has already been received.</p>
              ) : (
                <div className="space-y-3">
                  <div className="grid grid-cols-[1fr_70px_70px_90px_90px_100px] gap-2 px-1 text-xs font-semibold text-slate-500 uppercase tracking-wider">
                    <span>Product</span><span>Ordered</span><span>Received</span><span>Receive Qty</span><span>Batch #</span><span>Expiry</span>
                  </div>
                  {outstandingItems(receiveOrder).map((item) => {
                    const outstanding = (parseFloat(item.quantity_ordered) || 0) - (parseFloat(item.quantity_received) || 0)
                    return (
                      <div key={item.id} className="grid grid-cols-[1fr_70px_70px_90px_90px_100px] gap-2 items-center">
                        <span className="text-sm text-slate-200 truncate">{item.product_name}</span>
                        <span className="text-xs text-slate-400 font-mono">{item.quantity_ordered}</span>
                        <span className="text-xs text-slate-400 font-mono">{item.quantity_received}</span>
                        <input
                          type="number" min="0" max={outstanding} step="0.01" placeholder="0"
                          className="input text-xs py-1.5"
                          value={receiveQtys[item.id] ?? ''}
                          onChange={(e) => setReceiveQtys((prev) => ({ ...prev, [item.id]: e.target.value }))}
                        />
                        <input
                          type="text" placeholder="optional"
                          className="input text-xs py-1.5"
                          value={receiveBatch[item.id] ?? ''}
                          onChange={(e) => setReceiveBatch((prev) => ({ ...prev, [item.id]: e.target.value }))}
                        />
                        <DateInput
                          value={receiveExpiry[item.id] ?? ''}
                          onChange={(v) => setReceiveExpiry((prev) => ({ ...prev, [item.id]: v }))}
                        />
                      </div>
                    )
                  })}
                  <p className="text-[11px] text-slate-500">Batch # and Expiry are optional — leave blank if this product doesn't track them.</p>
                </div>
              )}

              <div className="flex gap-3 pt-2">
                <button type="button" onClick={() => setReceiveOrder(null)} className="btn-secondary flex-1 justify-center">Cancel</button>
                <button
                  type="button"
                  onClick={handleReceiveSubmit}
                  disabled={receiveSaving || outstandingItems(receiveOrder).length === 0}
                  className="btn-primary flex-1 justify-center"
                >
                  {receiveSaving ? <Loader2 size={16} className="animate-spin" /> : 'Record Receipt'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Purchase Return modal */}
      {returnOrder && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm">
          <div className="bg-surface-800 border border-surface-700 rounded-2xl w-full max-w-lg shadow-2xl animate-slide-up max-h-[90vh] overflow-y-auto">
            <div className="flex items-center justify-between p-6 border-b border-surface-700">
              <div>
                <h2 className="font-semibold text-white text-lg">Return Goods to Supplier</h2>
                <p className="text-slate-400 text-sm">{returnOrder.po_number} · {returnOrder.supplier_name}</p>
              </div>
              <button onClick={() => setReturnOrder(null)} className="btn-ghost p-1.5"><X size={18} /></button>
            </div>
            <div className="p-6 space-y-4">
              {returnableItems(returnOrder).length === 0 ? (
                <p className="text-sm text-slate-500">Nothing has been received against this order yet — there's nothing to return.</p>
              ) : (
                <div className="space-y-2">
                  <div className="grid grid-cols-[1fr_90px_100px] gap-2 px-1 text-xs font-semibold text-slate-500 uppercase tracking-wider">
                    <span>Product</span><span>Received</span><span>Return Qty</span>
                  </div>
                  {returnableItems(returnOrder).map((item) => (
                    <div key={item.id} className="grid grid-cols-[1fr_90px_100px] gap-2 items-center">
                      <span className="text-sm text-slate-200 truncate">{item.product_name}</span>
                      <span className="text-xs text-slate-400 font-mono">{item.quantity_received}</span>
                      <input
                        type="number" min="0" max={item.quantity_received} step="0.01" placeholder="0"
                        className="input text-xs py-1.5"
                        value={returnQtys[item.id] ?? ''}
                        onChange={(e) => setReturnQtys((prev) => ({ ...prev, [item.id]: e.target.value }))}
                      />
                    </div>
                  ))}
                </div>
              )}

              <div className="grid grid-cols-2 gap-4">
                <div>
                  <label className="label">Return Date</label>
                  <DateInput value={returnDate} onChange={setReturnDate} />
                </div>
                <div>
                  <label className="label">Refund Method <FieldTooltip text="How the refund is settled: reduce what you owe the supplier (debit note), or a cash/bank refund received back." /></label>
                  <select className="input" value={returnMethod} onChange={(e) => setReturnMethod(e.target.value as any)}>
                    <option value="ap">Reduce Payable (debit note)</option>
                    <option value="cash">Cash Refund</option>
                    <option value="bank">Bank Refund</option>
                  </select>
                </div>
                <div className="col-span-2">
                  <label className="label">Reason</label>
                  <textarea className="input resize-none" rows={2} placeholder="e.g. damaged goods, wrong item, quality issue…"
                    value={returnReason} onChange={(e) => setReturnReason(e.target.value)} />
                </div>
              </div>

              <div className="flex gap-3 pt-2">
                <button type="button" onClick={() => setReturnOrder(null)} className="btn-secondary flex-1 justify-center">Cancel</button>
                <button
                  type="button"
                  onClick={handleReturnSubmit}
                  disabled={returnSaving || returnableItems(returnOrder).length === 0}
                  className="btn-primary flex-1 justify-center"
                >
                  {returnSaving ? <Loader2 size={16} className="animate-spin" /> : 'Process Return'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* S3d: workflow explainer — the reviewer's own request was to
          understand the difference between a PO and a Supplier Invoice
          before anything else changed here. */}
      {showWorkflowInfo && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={() => setShowWorkflowInfo(false)} />
          <div className="relative card w-full max-w-lg p-6 space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-bold text-white">Purchase Order → Bill → Receipt</h2>
              <button onClick={() => setShowWorkflowInfo(false)} className="text-slate-400 hover:text-white"><X size={20} /></button>
            </div>
            <div className="space-y-3 text-sm text-slate-300">
              <div className="flex gap-3">
                <span className="badge-slate shrink-0 h-fit">1. PO</span>
                <p><span className="text-white font-medium">A Purchase Order is a commitment.</span> You're telling the supplier what you intend to buy. Nothing is owed yet and nothing posts to your books — it's a plan, not a transaction.</p>
              </div>
              <div className="flex gap-3">
                <span className="badge-blue shrink-0 h-fit">2. Bill</span>
                <p><span className="text-white font-medium">A Bill is a liability.</span> Money is now owed to the supplier — because you received their invoice. This can happen two ways: automatically, the moment you record goods arriving (see below), or explicitly via <span className="font-mono text-brand-400">Convert to Bill</span> on the PO, for when the invoice arrives before the goods do.</p>
              </div>
              <div className="flex gap-3">
                <span className="badge-green shrink-0 h-fit">3. Receipt</span>
                <p><span className="text-white font-medium">Receiving is a physical fact.</span> It's stock actually arriving in your warehouse — independent of whether you've been billed or paid yet. Use <span className="font-mono text-emerald-400">Receive Goods</span> whenever stock turns up, whether or not a bill already exists for this PO.</p>
              </div>
              <p className="text-xs text-slate-500 pt-2 border-t border-surface-700">
                In short: if the invoice comes first, use Convert to Bill, then Receive Goods when the stock arrives — you won't be billed twice. If the goods come first, just Receive Goods — the bill is created for you automatically.
              </p>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
