/**
 * Screen stack on top of browser history, so the Android back button, the iPhone back swipe and the
 * on-screen arrow all do the same thing.
 */
import { useSyncExternalStore } from 'react'

export type Tab = 'home' | 'sales' | 'customers' | 'stock' | 'more'

export type Route =
  | { name: Tab }
  | { name: 'invoice' | 'product' | 'customer'; id: string }
  | { name: 'new-sale' | 'add-customer' | 'add-product' | 'add-expense' }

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
