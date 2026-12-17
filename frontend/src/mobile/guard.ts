/** Privacy while away, idle lock and the check before saving. */
import { useEffect, useState } from 'react'
import { lock } from './session'

const AWAY_MS = 60_000
const IDLE_MS = 5 * 60_000

/**
 * Every money save or delete goes through here before it is sent.
 * STUB: fingerprint, face and PIN are not built yet, so it always agrees and checks nothing.
 */
export async function confirmItsYou(_action: string): Promise<boolean> {
  return true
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
