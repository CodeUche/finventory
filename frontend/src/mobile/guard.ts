/** Privacy while away, idle lock and the check before saving. */
import { useEffect, useState, useSyncExternalStore } from 'react'
import { currentScope, currentUserId, lock } from './session'
import { hasPin, pinEnteredRecently } from './pin'

const AWAY_MS = 60_000
const IDLE_MS = 5 * 60_000

export interface PinAsk { action: string; resolve: (ok: boolean) => void }
let asking: PinAsk | null = null
const askers = new Set<() => void>()
const setAsking = (next: PinAsk | null) => { asking = next; askers.forEach((fn) => fn()) }

/** What the PIN box on top of the screen shows. null when nothing is being asked. */
export const usePinAsk = (): PinAsk | null =>
  useSyncExternalStore((fn) => { askers.add(fn); return () => { askers.delete(fn) } }, () => asking)
export const finishPinAsk = (ok: boolean): void => { const a = asking; setAsking(null); a?.resolve(ok) }

/**
 * Recording a sale or a payment, signing out everywhere and removing a waiting item ask for the PIN again
 * when it was last typed more than 60 seconds ago. Wrong tries count in the same 5-try limit as the lock screen.
 * Returns false if the person backed out or was signed out.
 */
export async function confirmItsYou(action: string): Promise<boolean> {
  const user = currentScope()?.userId ?? currentUserId()
  if (!user || !hasPin(user) || pinEnteredRecently()) return true
  if (asking) return false
  return new Promise<boolean>((resolve) => setAsking({ action, resolve }))
}

/** Returns true while the app is in the background, so the screen can be covered. */
export function useAutoLock(active: boolean): boolean {
  const [hidden, setHidden] = useState(false)
  useEffect(() => {
    let leftAt = 0
    let lastTouch = Date.now()
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        leftAt = Date.now()
        setHidden(true)
      } else {
        if (active && leftAt && Date.now() - leftAt >= AWAY_MS) lock()
        leftAt = 0
        lastTouch = Date.now()
        setHidden(false)
      }
    }
    const touched = () => { lastTouch = Date.now() }
    const timer = setInterval(() => {
      if (active && Date.now() - lastTouch >= IDLE_MS) lock()
    }, 5_000)
    const events = ['pointerdown', 'keydown', 'scroll'] as const
    events.forEach((e) => window.addEventListener(e, touched, { passive: true }))
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      clearInterval(timer)
      events.forEach((e) => window.removeEventListener(e, touched))
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [active])
  return hidden
}
