/**
 * Screen stack on top of browser history, so the Android back button, the iPhone back swipe and the
 * on-screen arrow all do the same thing.
 */
import { useSyncExternalStore } from 'react'

export type Tab = 'home' | 'sales' | 'customers' | 'stock' | 'more'

export type Route =
  | { name: Tab }
  | { name: 'invoice' | 'product' | 'customer' | 'record-payment'; id: string }
  | { name: 'new-sale' | 'add-customer' | 'add-product' | 'add-expense' | 'waiting' | 'phones' | 'delete-account' }

const HOME: Route = { name: 'home' }
const read = (): Route => (window.history.state as { route?: Route } | null)?.route ?? HOME

let current: Route = read()
const listeners = new Set<() => void>()
function emit() {
  current = read()
  window.scrollTo(0, 0)
  listeners.forEach((fn) => fn())
}
window.addEventListener('popstate', emit)

export function go(route: Route): void {
  window.history.pushState({ route }, '')
  emit()
}
/** Swap the current screen (tab switches, and after saving a form). */
export function replace(route: Route): void {
  window.history.replaceState({ route }, '')
  emit()
}
export function back(): void {
  if (window.history.state) window.history.back()
  else replace(HOME)
}

export function useRoute(): Route {
  return useSyncExternalStore(
    (fn) => { listeners.add(fn); return () => { listeners.delete(fn) } },
    () => current,
  )
}

/**
 * Called by the Android shell when the phone back button is pressed. Returns true when it
 * went back a screen, false when the app should close (already on Home).
 */
;(window as unknown as { __phoneBack: () => boolean }).__phoneBack = () => {
  if (current.name === 'home') return false
  const isTab = ['sales', 'customers', 'stock', 'more'].includes(current.name)
  if (isTab || window.history.length <= 1) replace(HOME)
  else window.history.back()
  return true
}
