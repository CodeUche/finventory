import { useCallback, useEffect, useState } from 'react'
import toast from 'react-hot-toast'
import { Clock, Download } from 'lucide-react'
import { inventoryApi } from '@/services/api'
import { confirmDialog, promptDialog } from '@/lib/dialog'
import { apiErrorMessage } from '@/lib/utils'
import { saveBlobFile } from '@/lib/saveBlobFile'
import { useIsOnline } from '@/hooks/useIsOnline'

export interface WriteOffRequest {
  id: string
  status: 'pending' | 'approved' | 'rejected'
  product_name: string
  warehouse_name: string
  quantity: string
  reason: string
  reason_code: string
  requested_by_email: string
  has_attachment: boolean
  created_at: string
}

/** The words shown after a manager or admin raises a write-off and the server answers "202, pending". */
export const WRITEOFF_WAITING_TEXT = 'Waiting for an owner or admin to approve'

/** True when the server answered that a second person must approve before any stock moves. */
export const isWriteoffPending = (res: { status?: number; data?: { status?: string } } | undefined | null) =>
  res?.status === 202 || res?.data?.status === 'pending'

/**
 * Casualty write-offs waiting for approval. A manager can see them; an owner or admin can approve or reject,
 * except the one who asked (the server refuses that too, we only say so up front).
 */
export default function WriteOffRequests({
  canDecide, userEmail, refreshKey = 0, onChanged,
}: {
  canDecide: boolean
  userEmail?: string
  /** Bump to reload the list (for example after a new request was raised). */
  refreshKey?: number
  onChanged?: () => void
}) {
  const online = useIsOnline()
  const [rows, setRows] = useState<WriteOffRequest[]>([])
  const [busy, setBusy] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const { data } = await inventoryApi.writeoffRequests({ status: 'pending' })
      setRows(data?.results ?? data ?? [])
    } catch { /* a person without access, or offline: nothing to show */ setRows([]) }
  }, [])
  useEffect(() => { load() }, [load, refreshKey])

  const run = async (id: string, work: () => Promise<unknown>, ok: string, fallback: string) => {
    setBusy(id)
    try { await work(); toast.success(ok); await load(); onChanged?.() }
    catch (e) { toast.error(apiErrorMessage(e, fallback)) }
    finally { setBusy(null) }
  }

  const approve = async (r: WriteOffRequest) => {
    if (!(await confirmDialog(`Approve taking ${r.quantity.replace('-', '')} of ${r.product_name} off the stock as a loss?`, { confirmText: 'Approve', danger: false }))) return
    await run(r.id, () => inventoryApi.approveWriteoff(r.id), 'Approved. The stock has been taken off.', 'Could not approve this write-off')
  }
  const reject = async (r: WriteOffRequest) => {
    const note = await promptDialog('Why are you rejecting this?', { optional: true, multiline: true, confirmText: 'Reject' })
    if (note === null) return
    await run(r.id, () => inventoryApi.rejectWriteoff(r.id, note), 'Write-off rejected. No stock was changed.', 'Could not reject this write-off')
  }
  const openReport = async (r: WriteOffRequest) => {
    try {
      const res = await inventoryApi.writeoffRequestAttachment(r.id)
      await saveBlobFile(res.data as Blob, `writeoff-report-${r.id.slice(0, 8)}`)
    } catch (e) { toast.error(apiErrorMessage(e, 'Could not open the report')) }
  }

  if (rows.length === 0) return null
  return (
    <div className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 space-y-3" data-testid="writeoff-requests">
      <p className="flex items-center gap-2 text-sm font-semibold text-amber-300"><Clock size={15} /> {WRITEOFF_WAITING_TEXT}</p>
      {!online && <p className="text-xs text-amber-400">Connect to the internet to approve or reject a write-off.</p>}
      {rows.map((r) => {
        const own = !!userEmail && r.requested_by_email.toLowerCase() === userEmail.toLowerCase()
        return (
          <div key={r.id} className="flex flex-wrap items-center justify-between gap-2 text-sm" data-testid={`writeoff-${r.id}`}>
            <div>
              <p className="text-white font-medium">{r.product_name} · {r.quantity} at {r.warehouse_name}</p>
              <p className="text-xs text-slate-400">Asked by {r.requested_by_email}. {r.reason}</p>
              {r.has_attachment && (
                <button type="button" className="text-xs text-brand-400 inline-flex items-center gap-1 mt-0.5" onClick={() => openReport(r)}>
                  <Download size={12} /> View the report
                </button>
              )}
            </div>
            {canDecide && (
              <div className="flex flex-wrap items-center gap-2">
                {own
                  ? <span className="text-xs text-slate-400">You asked for this, so someone else has to approve it.</span>
                  : <button className="btn-primary" disabled={busy === r.id || !online} onClick={() => approve(r)}>Approve</button>}
                <button className="btn-secondary" disabled={busy === r.id || !online} onClick={() => reject(r)}>Reject</button>
              </div>
            )}
          </div>
        )
      })}
    </div>
  )
}
