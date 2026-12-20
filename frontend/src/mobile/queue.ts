/**
 * The waiting-to-send list. ONLY two kinds of save may wait here, because both are safe to repeat:
 * a new sale and a payment received. Each one carries an Idempotency-Key made once, so sending it
 * again (after a dropped reply, a restart or a retry) can never create a second sale or payment.
 *
 * Every item is written to the phone BEFORE the first send, so closing or losing the app in the middle
 * of a save loses nothing. An item leaves the list only when the server has answered for it.
 *
 * Nothing else is ever queued: edits, deletes, customers, products, expenses and sign-in calls need a
 * live answer.
 */
import { useMemo, useSyncExternalStore } from 'react'
import { ApiError, currentScope, isSignedIn, registerWipe, request, useSession } from './session'
import { readJson, writeJson } from './storage'

export type QueueKind = 'sale' | 'payment'

export interface QueueItem {
  /** The Idempotency-Key. One per save, the same every time it is sent. */
  id: string
  kind: QueueKind
  userId: string
  orgId: string
  path: string
  body: object
  /** Words for the list: "New sale", "Payment on INV-000123". */
  title: string
  detail: string
  createdAt: number
  state: 'waiting' | 'failed'
  attempts: number
  error?: string
  /** Too old to send. Only Remove is offered. */
  expired?: boolean
}

const STORE_KEY = 'audity.phone.queue.v1'
const MAX_ATTEMPTS = 8
/** An item older than 72 hours is never sent by itself: the figures or the stock may have changed. */
export const MAX_AGE_MS = 72 * 60 * 60 * 1000
export const TOO_OLD = 'Not sent: saved more than 3 days ago, check the Audity desktop app.'
const UUID = '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
const SALE_PATH = /^\/sales\/invoices\/$/
const PAYMENT_PATH = new RegExp(`^/sales/invoices/${UUID}/pay/$`)

/** The only addresses a waiting item may use. */
export function kindForPath(path: string): QueueKind | null {
  if (SALE_PATH.test(path)) return 'sale'
  if (PAYMENT_PATH.test(path)) return 'payment'
  return null
}

function load(): QueueItem[] {
  const raw = readJson<unknown>(STORE_KEY, [])
  if (!Array.isArray(raw)) return []
  return raw.filter((r): r is QueueItem => !!r && typeof r === 'object'
    && typeof (r as QueueItem).id === 'string' && kindForPath((r as QueueItem).path) !== null)
}

let items: QueueItem[] = load()
const listeners = new Set<() => void>()

function commit(next: QueueItem[]): void {
  items = next
  writeJson(STORE_KEY, items)
  listeners.forEach((fn) => fn())
}
const subscribe = (fn: () => void) => { listeners.add(fn); return () => { listeners.delete(fn) } }

const mine = (list: QueueItem[], scope: { userId: string; orgId: string } | null) =>
  scope ? list.filter((i) => i.userId === scope.userId && i.orgId === scope.orgId) : []

/** The items of the signed-in person and business, oldest first. */
export function useQueue(): QueueItem[] {
  const all = useSyncExternalStore(subscribe, () => items)
  const session = useSession()
  const userId = session?.user.id
  const orgId = session?.org?.id
  return useMemo(
    () => mine(all, userId && orgId ? { userId, orgId } : null).sort((a, b) => a.createdAt - b.createdAt),
    [all, userId, orgId],
  )
}

/** For the code that is not a screen. */
export const queuedItems = (): QueueItem[] => mine(items, currentScope())

export type Outcome =
  | { kind: 'sent'; data: unknown }
  | { kind: 'offline' }
  | { kind: 'later'; error: ApiError }
  | { kind: 'rejected'; error: ApiError }
  | { kind: 'ended' }
  | { kind: 'busy' }
  | { kind: 'expired' }

const inFlight = new Set<string>()

function classify(e: unknown): Outcome {
  if (!(e instanceof ApiError)) return { kind: 'later', error: new ApiError('Something went wrong. Please try again.', 500) }
  if (e.status === 0) return { kind: 'offline' }
  if (e.status === 401) return { kind: 'ended' }
  if (e.status >= 500 || e.status === 429 || e.status === 408 || e.status === 409) return { kind: 'later', error: e }
  return { kind: 'rejected', error: e }
}

/** One send of one item. Never throws. The same key goes out every time. */
async function sendOne(item: QueueItem): Promise<Outcome> {
  if (inFlight.has(item.id)) return { kind: 'busy' }
  if (Date.now() - item.createdAt > MAX_AGE_MS) return { kind: 'expired' }
  inFlight.add(item.id)
  try {
    const data = await request<unknown>(item.path, {
      method: 'POST', body: item.body, idempotencyKey: item.id,
      // When this was saved on the phone (UTC). The server refuses anything older than 72 hours.
      headers: { 'X-Client-Created-At': new Date(item.createdAt).toISOString() },
    })
    return { kind: 'sent', data }
  } catch (e) {
    return classify(e)
  } finally {
    inFlight.delete(item.id)
  }
}

const without = (id: string) => items.filter((i) => i.id !== id)
const patch = (id: string, change: Partial<QueueItem>) => items.map((i) => (i.id === id ? { ...i, ...change } : i))

export interface SubmitSpec {
  /** The save attempt's Idempotency-Key. */
  key: string
  path: string
  body: object
  title: string
  detail: string
}

export type SubmitResult<T> = { state: 'sent'; data: T } | { state: 'queued'; why: 'offline' | 'later' }

/**
 * Save a sale or a payment. The item is written to the phone first, then sent. If the phone is offline
 * (or the server is busy) it stays in the list and goes later; if the server refuses it for a real
 * reason the error is thrown so the person can fix it, and nothing is left waiting.
 */
export async function submit<T>(spec: SubmitSpec): Promise<SubmitResult<T>> {
  const scope = currentScope()
  const kind = kindForPath(spec.path)
  if (!scope || !kind) throw new ApiError('This cannot be saved on this phone for later.', 0)
  let item = items.find((i) => i.id === spec.key)
  if (!item) {
    item = {
      id: spec.key, kind, userId: scope.userId, orgId: scope.orgId, path: spec.path, body: spec.body,
      title: spec.title, detail: spec.detail, createdAt: Date.now(), state: 'waiting', attempts: 0,
    }
    commit([...items, item])
  }
  const out = await sendOne(item)
  switch (out.kind) {
    case 'sent':
      commit(without(item.id))
      return { state: 'sent', data: out.data as T }
    case 'rejected':
      commit(without(item.id))
      throw out.error
    case 'later':
      commit(patch(item.id, { attempts: item.attempts + 1 }))
      return { state: 'queued', why: 'later' }
    case 'expired':
      commit(patch(item.id, { state: 'failed', expired: true, error: TOO_OLD }))
      return { state: 'queued', why: 'later' }
    case 'busy':
    case 'offline':
    case 'ended':
    default:
      return { state: 'queued', why: 'offline' }
  }
}

let flushing: Promise<{ sent: number; failed: number }> | null = null

/** Try every waiting item of this person and business, oldest first. One run at a time. */
export function flushQueue(): Promise<{ sent: number; failed: number }> {
  flushing ??= (async () => {
    let sent = 0
    let failed = 0
    const scope = currentScope()
    if (!scope || !isSignedIn()) return { sent, failed }
    for (const item of mine(items, scope).filter((i) => i.state === 'waiting').sort((a, b) => a.createdAt - b.createdAt)) {
      if (currentScope()?.userId !== scope.userId) break
      const out = await sendOne(item)
      if (out.kind === 'sent') {
        commit(without(item.id))
        sent += 1
      } else if (out.kind === 'expired') {
        commit(patch(item.id, { state: 'failed', expired: true, error: TOO_OLD }))
        failed += 1
      } else if (out.kind === 'rejected') {
        commit(patch(item.id, { state: 'failed', error: out.error.message, attempts: item.attempts + 1 }))
        failed += 1
      } else if (out.kind === 'later') {
        const attempts = item.attempts + 1
        if (attempts >= MAX_ATTEMPTS) {
          commit(patch(item.id, { state: 'failed', attempts, error: 'We could not send this after many tries. Try again later, or record it in the Audity desktop app.' }))
          failed += 1
        } else {
          commit(patch(item.id, { attempts }))
        }
        if (out.error.status >= 500 || out.error.status === 429) break
      } else if (out.kind === 'offline' || out.kind === 'ended') {
        break
      }
    }
    return { sent, failed }
  })().finally(() => { flushing = null })
  return flushing
}

/** Put a failed item back in line and try it now. */
export function retryItem(id: string): Promise<{ sent: number; failed: number }> {
  if (items.find((i) => i.id === id)?.expired) return Promise.resolve({ sent: 0, failed: 0 })
  commit(patch(id, { state: 'waiting', attempts: 0, error: undefined }))
  return flushQueue()
}

export function removeItem(id: string): void {
  commit(without(id))
}

/** How many items of this person are still on the phone (any business). */
export const unsentCount = (userId: string): number => items.filter((i) => i.userId === userId).length

/** Signing out for good takes the waiting list with it. Idle lock and closing the app do not. */
registerWipe(() => commit([]))

/** After the account is closed: nothing of this person stays on the phone. */
export function clearQueueFor(userId: string): void {
  commit(items.filter((i) => i.userId !== userId))
}

/** Sends waiting items when the phone is back online, the app comes forward, and every 30 seconds. */
export function startQueueRunner(onResult?: (r: { sent: number; failed: number }) => void): () => void {
  const run = () => {
    if (!mine(items, currentScope()).some((i) => i.state === 'waiting')) return
    void flushQueue().then((r) => { if (r.sent || r.failed) onResult?.(r) })
  }
  const onVisible = () => { if (document.visibilityState === 'visible') run() }
  window.addEventListener('online', run)
  document.addEventListener('visibilitychange', onVisible)
  const timer = setInterval(run, 30_000)
  run()
  return () => {
    window.removeEventListener('online', run)
    document.removeEventListener('visibilitychange', onVisible)
    clearInterval(timer)
  }
}

/** For tests only. */
export function __reloadFromStorage(): void {
  items = load()
  inFlight.clear()
  flushing = null
}
