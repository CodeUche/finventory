/**
 * The one place that holds the sign-in passes. Screens never see them.
 *
 * Passes live in memory only: nothing goes to localStorage, sessionStorage, IndexedDB, cookies or
 * files, so every launch means signing in again. The passes are never decoded here and nothing
 * about the person or the request is logged.
 *
 * The web/desktop client (services/api.ts, store/authStore.ts) is deliberately not imported.
 */
import { useSyncExternalStore } from 'react'
import type { Organisation, User } from '@/types'

// Only a full web address or a path starting with one slash is accepted; anything else
// (for example a shell that rewrote "/api/v1" into a file path) falls back to the same-site path.
const configured = import.meta.env.VITE_API_BASE_URL ?? ''
const BASE = (/^https:\/\//.test(configured) || /^http:\/\//.test(configured) || /^\/(?!\/)/.test(configured)
  ? configured : '/api/v1').replace(/\/+$/, '')

/** What the screens may know about the signed-in person. */
export interface SessionView {
  user: User
  org: Organisation | null
  locked: boolean
}

let passes: { access: string; refresh: string } | null = null
let view: SessionView | null = null
/** The business every request is for. Sent as X-Organisation-ID, never as a query value. */
let orgId: string | null = null
/** Goes up on every sign-in and wipe, so a late answer can never revive an old session. */
let generation = 0

const listeners = new Set<() => void>()
function publish(next: SessionView | null) {
  view = next
  listeners.forEach((fn) => fn())
}
function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => { listeners.delete(fn) }
}
export const useSession = () => useSyncExternalStore(subscribe, () => view)

export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly code = '') {
    super(message)
  }
}

/** The server answers errors as {error:{code,message,detail}}, {detail} or {field:[...]}. */
function readError(status: number, body: unknown): ApiError {
  let message = ''
  let code = ''
  if (body && typeof body === 'object') {
    const b = body as Record<string, unknown>
    const e = b.error
    if (typeof e === 'string') message = e
    else if (e && typeof e === 'object') {
      const env = e as { message?: unknown; code?: unknown; detail?: unknown }
      if (typeof env.message === 'string') message = env.message
      if (typeof env.code === 'string') code = env.code
      const fields = fieldMessages(env.detail)
      if (fields) message = fields
    } else if (typeof b.detail === 'string') message = b.detail
    else message = fieldMessages(b) ?? ''
  }
  if (!message) {
    message = status >= 500 ? 'Something went wrong on our side. Please try again.' : 'That did not work. Please try again.'
  }
  return new ApiError(message, status, code)
}

function fieldMessages(detail: unknown): string | null {
  if (!detail || typeof detail !== 'object' || Array.isArray(detail)) return null
  const parts: string[] = []
  for (const [field, value] of Object.entries(detail as Record<string, unknown>)) {
    if (field === 'detail' || field === 'code') continue
    const first = Array.isArray(value) ? value[0] : value
    if (typeof first !== 'string') continue
    parts.push(field === 'non_field_errors' ? first : `${field.replace(/_/g, ' ')}: ${first}`)
  }
  return parts.length ? parts.join(' ') : null
}

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PATCH'
  body?: object
  params?: Record<string, string | number | undefined>
  /** One key per save attempt, the same key again on a retry. */
  idempotencyKey?: string
}

async function send(path: string, opts: RequestOptions, anonymous = false): Promise<Response> {
  const query = Object.entries(opts.params ?? {})
    .filter(([, v]) => v !== undefined && v !== '')
    .map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`)
    .join('&')
  const headers: Record<string, string> = {}
  if (opts.body) headers['Content-Type'] = 'application/json'
  if (!anonymous && passes) {
    headers.Authorization = `Bearer ${passes.access}`
    if (orgId) headers['X-Organisation-ID'] = orgId
  }
  if (opts.idempotencyKey) headers['Idempotency-Key'] = opts.idempotencyKey
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(), 30_000)
  try {
    return await fetch(`${BASE}${path}${query ? `?${query}` : ''}`, {
      method: opts.method ?? 'GET',
      headers,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      signal: ctrl.signal,
      cache: 'no-store',
      credentials: 'omit',
    })
  } catch {
    throw new ApiError('No connection. Check your internet and try again.', 0)
  } finally {
    clearTimeout(timer)
  }
}

async function answer<T>(res: Response): Promise<T> {
  let text: string
  try {
    text = await res.text()
  } catch {
    throw new ApiError('No connection. Check your internet and try again.', 0)
  }
  let body: unknown = null
  try { body = JSON.parse(text) } catch { body = null }
  if (!res.ok) throw readError(res.status, body)
  return body as T
}

// One renewal at a time: the server replaces the refresh pass and blocks the old one.
let renewing: Promise<boolean> | null = null
function renew(): Promise<boolean> {
  renewing ??= (async () => {
    const mine = generation
    if (!passes) return false
    const res = await send('/auth/token/refresh/', { method: 'POST', body: { refresh: passes.refresh } }, true)
    if (mine !== generation) return false
    if (res.status === 400 || res.status === 401) { wipe(); return false }
    if (!res.ok) return false
    const data = (await res.json()) as { access: string; refresh?: string }
    if (mine !== generation || !passes) return false
    passes = { access: data.access, refresh: data.refresh ?? passes.refresh }
    return true
  })().finally(() => { renewing = null })
  return renewing
}

async function attempt<T>(path: string, opts: RequestOptions): Promise<T> {
  const mine = generation
  let res = await send(path, opts)
  if (res.status === 401 && mine === generation && (await renew())) res = await send(path, opts)
  return answer<T>(res)
}

export async function request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  try {
    return await attempt<T>(path, opts)
  } catch (e) {
    // A read can safely be asked again once if the connection dropped. A save is never repeated here.
    if (e instanceof ApiError && e.status === 0 && (opts.method ?? 'GET') === 'GET') return attempt<T>(path, opts)
    throw e
  }
}

export interface Page<T> {
  count: number
  results: T[]
}

/** Some list endpoints are paged and some are plain arrays. */
export async function list<T>(path: string, params?: RequestOptions['params']): Promise<Page<T>> {
  const data = await request<Page<T> | T[] | null>(path, { params })
  if (Array.isArray(data)) return { count: data.length, results: data }
  if (!data || !Array.isArray(data.results)) throw new ApiError('The answer from the server was not readable. Please try again.', 0)
  return data
}

// ── Sign in ─────────────────────────────────────────────────────────────────
export type Credentials =
  | { email: string; password: string }
  | { username: string; org_slug: string; password: string }

interface SignedIn {
  user: User
  organisations?: Organisation[]
}
/** Email and team sign-in put the passes at the top level; 2-step puts them under "tokens". */
type LoginAnswer = SignedIn & {
  mfa_required?: boolean
  mfa_token?: string
  access?: string
  refresh?: string
  tokens?: { access: string; refresh: string }
}

let pendingCode = ''

async function open(data: LoginAnswer): Promise<void> {
  const access = data.tokens?.access ?? data.access
  const refresh = data.tokens?.refresh ?? data.refresh
  if (!access || !refresh) throw new ApiError('Sign in did not work. Please try again.', 0)
  generation += 1
  passes = { access, refresh }
  // The sign-in answer can carry only the business id, so the full record is read before the app opens.
  const first = data.organisations?.[0] ?? null
  try {
    orgId = first?.id ?? null
    const full = (await list<Organisation>('/tenancy/organisations/')).results
    const mine = full.find((o) => !first || o.id === first.id) ?? full[0] ?? first
    publish({ user: data.user, org: mine, locked: false })
  } catch (e) {
    wipe()
    throw e
  }
}

/** 'code' means the account has 2-step and verifyCode() must follow. */
export async function signIn(credentials: Credentials): Promise<'done' | 'code'> {
  const path = 'username' in credentials ? '/auth/staff-login/' : '/auth/login/'
  const data = await answer<LoginAnswer>(await send(path, { method: 'POST', body: credentials }, true))
  if (data.mfa_required && data.mfa_token) {
    pendingCode = data.mfa_token
    return 'code'
  }
  await open(data)
  return 'done'
}

export async function verifyCode(code: string): Promise<void> {
  const data = await answer<LoginAnswer>(
    await send('/auth/mfa/verify/', { method: 'POST', body: { mfa_token: pendingCode, code } }, true))
  pendingCode = ''
  await open(data)
}

export function cancelCode(): void {
  pendingCode = ''
}

// ── Sign out and lock ───────────────────────────────────────────────────────
/** The one wipe: passes, the person, and the screen history. */
function wipe(): void {
  generation += 1
  passes = null
  orgId = null
  pendingCode = ''
  window.history.replaceState(null, '')
  publish(null)
}

export async function signOut(): Promise<void> {
  try {
    // If the access pass has run out, renew first, so the newest refresh pass is the one cancelled.
    let res = passes ? await send('/auth/profile/', {}) : null
    if (res?.status === 401) await renew()
    if (passes) res = await send('/auth/logout/', { method: 'POST', body: { refresh: passes.refresh } })
  } catch {
    // Server not reachable: this phone is wiped all the same.
  } finally {
    wipe()
  }
}

export function lock(): void {
  if (view && !view.locked) publish({ ...view, locked: true })
}

/** STUB: fingerprint, face and PIN are not built in this test build, so nothing is checked. */
export function unlock(): void {
  if (view?.locked) publish({ ...view, locked: false })
}
