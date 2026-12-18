import { useCallback, useEffect, useRef, useState } from 'react'
import { subscriptionApi } from '@/services/api'

export type CheckResult = 'confirmed' | 'pending' | 'none' | 'error'

const POLL_MS = 3000
const MAX_TRIES = 100

/**
 * Asks the server whether a subscription payment has gone through (the same
 * check the paywall Renew button uses), once or by polling after the checkout
 * window opens. `onConfirmed` runs once when the server says the plan is active.
 */
export function usePaymentCheck(onConfirmed: () => void) {
  const timer = useRef<ReturnType<typeof setInterval> | null>(null)
  const lastRef = useRef<string | null>(null)
  const confirmed = useRef(onConfirmed)
  const [watching, setWatching] = useState(false)
  useEffect(() => { confirmed.current = onConfirmed }, [onConfirmed])

  const stop = useCallback(() => {
    if (timer.current) { clearInterval(timer.current); timer.current = null }
    setWatching(false)
  }, [])
  useEffect(() => stop, [stop])

  const checkNow = useCallback(async (reference?: string | null): Promise<CheckResult> => {
    const ref = reference ?? lastRef.current
    if (!ref) return 'none'
    try {
      const { data } = await subscriptionApi.checkPayment(ref)
      if (data?.status === 'success') {
        stop()
        confirmed.current()
        return 'confirmed'
      }
      return 'pending'
    } catch {
      return 'error'
    }
  }, [stop])

  /** Remember the reference and keep checking every few seconds for about five minutes. */
  const watch = useCallback((reference: string) => {
    lastRef.current = reference
    if (timer.current) clearInterval(timer.current)
    setWatching(true)
    let tries = 0
    timer.current = setInterval(async () => {
      tries += 1
      if (tries > MAX_TRIES) { stop(); return }
      await checkNow(reference)
    }, POLL_MS)
  }, [checkNow, stop])

  const remember = useCallback((reference: string) => { lastRef.current = reference }, [])

  return { watch, stop, checkNow, remember, watching }
}
