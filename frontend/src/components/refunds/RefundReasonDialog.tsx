import { useEffect, useState, type ReactNode } from 'react'
import { X, Loader2 } from 'lucide-react'
import { useEscapeLayer } from '@/lib/escapeStack'
import { REFUND_REASONS, reasonError } from '@/lib/refundReasons'
import { OFFLINE_MONEY_MESSAGE } from '@/hooks/useIsOnline'

interface Props {
  title: string
  /** Plain-words lines saying what will happen. */
  summary?: string[]
  /** True when money was taken: the note is then required (10+ characters). */
  moneyTaken: boolean
  confirmText: string
  /** Extra fields above the reason (amount, method...). */
  extra?: ReactNode
  /** Return a plain-words problem to block the save, or null. */
  extraError?: () => string | null
  busy?: boolean
  offline?: boolean
  onSubmit: (reason: { reason_code: string; reason_note: string }) => void
  onClose: () => void
}

/** The one reason pick-list + note used by void, partial refund and credit cash-out. In-app, never a native box. */
export default function RefundReasonDialog({
  title, summary = [], moneyTaken, confirmText, extra, extraError, busy = false, offline = false, onSubmit, onClose,
}: Props) {
  const [code, setCode] = useState('')
  const [note, setNote] = useState('')
  const [touched, setTouched] = useState(false)
  useEscapeLayer(true, onClose)
  useEffect(() => { setTouched(false) }, [code, note])

  const problem = reasonError(code, note, moneyTaken) ?? (extraError ? extraError() : null)
  const submit = () => {
    setTouched(true)
    if (problem || busy || offline) return
    onSubmit({ reason_code: code, reason_note: note.trim() })
  }

  return (
    <div className="fixed inset-0 z-[95] flex items-center justify-center p-4" role="dialog" aria-modal="true" aria-label={title}>
      <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={onClose} />
      <div className="relative ds-dialog" data-kit-skip="">
        <button type="button" onClick={onClose} className="ds-dialog-x" aria-label="Close"><X size={20} /></button>
        <h2 className="ds-dialog-title">{title}</h2>
        {summary.map((line) => <p key={line} className="ds-dialog-text">{line}</p>)}
        <div className="text-left mt-4 space-y-3">
          {extra}
          <div>
            <label className="label" htmlFor="refund-reason">Why?</label>
            <select id="refund-reason" className="input" value={code} onChange={(e) => setCode(e.target.value)}>
              <option value="">Choose a reason</option>
              {REFUND_REASONS.map((r) => <option key={r.value} value={r.value}>{r.label}</option>)}
            </select>
          </div>
          <div>
            <label className="label" htmlFor="refund-note">
              Note {moneyTaken || code === 'other' ? '(required, at least 10 characters)' : '(optional)'}
            </label>
            <textarea id="refund-note" className="input" rows={3} maxLength={500} value={note}
              onChange={(e) => setNote(e.target.value)} placeholder="Say what happened, in a few words" />
          </div>
          {touched && problem && <p role="alert" className="text-sm text-red-400">{problem}</p>}
          {offline && <p role="alert" className="text-sm text-amber-400">{OFFLINE_MONEY_MESSAGE}</p>}
        </div>
        <div className="ds-dialog-actions">
          <button type="button" className="btn-secondary" onClick={onClose}>Cancel</button>
          <button type="button" className="btn-primary justify-center" onClick={submit} disabled={busy || offline}>
            {busy ? <Loader2 size={16} className="animate-spin" /> : confirmText}
          </button>
        </div>
      </div>
    </div>
  )
}
