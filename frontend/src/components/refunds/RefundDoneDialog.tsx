import { useState } from 'react'
import { X, Loader2 } from 'lucide-react'
import DateInput from '@/components/DateInput'
import { useEscapeLayer } from '@/lib/escapeStack'

interface Props {
  amountText: string
  busy?: boolean
  onSubmit: (data: { done_on: string; provider_reference: string }) => void
  onClose: () => void
}

const todayStr = () => new Date().toISOString().split('T')[0]

/** "Mark refund done": the date the money went back and the provider or bank reference. */
export default function RefundDoneDialog({ amountText, busy = false, onSubmit, onClose }: Props) {
  const [doneOn, setDoneOn] = useState(todayStr())
  const [ref, setRef] = useState('')
  const [touched, setTouched] = useState(false)
  useEscapeLayer(true, onClose)
  const problem = !ref.trim() ? 'Enter the provider or bank reference for this refund.'
    : !doneOn ? 'Enter the date the money went back.'
    : doneOn > todayStr() ? 'The date cannot be in the future.' : null
  return (
    <div className="fixed inset-0 z-[95] flex items-center justify-center p-4" role="dialog" aria-modal="true" aria-label="Mark refund done">
      <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={onClose} />
      <div className="relative ds-dialog" data-kit-skip="">
        <button type="button" onClick={onClose} className="ds-dialog-x" aria-label="Close"><X size={20} /></button>
        <h2 className="ds-dialog-title">Mark refund done</h2>
        <p className="ds-dialog-text">Only confirm this once {amountText} has really gone back to the customer.</p>
        <div className="text-left mt-4 space-y-3">
          <div><label className="label">Date it went back</label><DateInput value={doneOn} onChange={setDoneOn} /></div>
          <div>
            <label className="label" htmlFor="refund-ref">Provider or bank reference</label>
            <input id="refund-ref" className="input" value={ref} maxLength={100} onChange={(e) => setRef(e.target.value)} placeholder="For example the Paystack refund number" />
          </div>
          {touched && problem && <p role="alert" className="text-sm text-red-400">{problem}</p>}
        </div>
        <div className="ds-dialog-actions">
          <button type="button" className="btn-secondary" onClick={onClose}>Cancel</button>
          <button type="button" className="btn-primary justify-center" disabled={busy}
            onClick={() => { setTouched(true); if (!problem) onSubmit({ done_on: doneOn, provider_reference: ref.trim() }) }}>
            {busy ? <Loader2 size={16} className="animate-spin" /> : 'Mark done'}
          </button>
        </div>
      </div>
    </div>
  )
}
