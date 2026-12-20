/** One save attempt: one Idempotency-Key, the check before saving, and plain error words. */
import { useRef, useState } from 'react'
import { newIdempotencyKey } from '@/lib/idempotency'
import { confirmItsYou } from './guard'
import { ApiError } from './session'
import { errorText } from './ui'

function saveError(e: unknown): string {
  if (e instanceof ApiError && e.status === 0) {
    return 'No connection. This may or may not have been saved, so look at the list before you try again.'
  }
  return errorText(e)
}

/** The key of the attempt in progress, for the screens that save through the waiting-to-send list. */
export function useSaver() {
  // The same key goes out again on a retry of the same attempt, and a fresh one after a save worked.
  const key = useRef(newIdempotencyKey())
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function run(action: string, job: (idempotencyKey: string) => Promise<void>): Promise<boolean> {
    if (busy) return false
    setBusy(true)
    setError('')
    try {
      if (!(await confirmItsYou(action))) return false
      await job(key.current)
      key.current = newIdempotencyKey()
      return true
    } catch (e) {
      // A clear "no" from the server means nothing was saved, so the next try is a new attempt
      // (the person may have changed the form). A dropped connection keeps the key.
      if (e instanceof ApiError && e.status >= 400 && e.status < 500 && ![408, 409, 429].includes(e.status)) {
        key.current = newIdempotencyKey()
      }
      setError(saveError(e))
      return false
    } finally {
      setBusy(false)
    }
  }
  return { busy, error, setError, run }
}

/** A plain amount such as 2500 or 2500.50 (at most 2 decimal places). */
export const isAmount = (v: string) => /^\d{1,12}(\.\d{1,2})?$/.test(v.trim())
