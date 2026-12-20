/**
 * The one place that holds the sign-in passes. Screens never see them.
 *
 * Talks to the phone server (/api/v1/mobile/...): own sign-in with the 2-step code, short passes that
 * are swapped on every renewal, and "Authorization: Mobile <pass>" on every request.
 *
 * Passes live in memory only: nothing goes to localStorage, sessionStorage, IndexedDB, cookies or
 * files, so closing the app means signing in again. The passes are never decoded here and nothing
 * about the person or the request is logged.
 *
 * The desktop client (services/api.ts, store/authStore.ts) is deliberately not imported.
 */
import { useSyncExternalStore } from 'react'
import { Capacitor } from '@capacitor/core'
import { APP_VERSION } from './config'
import { readText, writeText } from './storage'

// A release bundle only ever talks to an https address (the build refuses anything else). In tests and in the
// local test bundle a path starting with one slash is also fine, for the same-site proxy.
const configured = import.meta.env.VITE_API_BASE_URL ?? ''
const release = typeof __PHONE_RELEASE__ !== 'undefined' && __PHONE_RELEASE__
const BASE = (/^https:\/\//.test(configured) || (!release && (/^http:\/\//.test(configured) || /^\/(?!\/)/.test(configured)))
  ? configured : release ? 'https://invalid.invalid' : '/api/v1').replace(/\/+$/, '')

/** What the owner chose for this person on this phone: Off, View (read only) or Full. */
export type Level = 'off' | 'view' | 'full'

export interface PhoneUser {
  id: string
  email: string
  first_name: string
  last_name: string
}

/** One business the person belongs to, as GET /mobile/me/ and sign-in describe it. */
export interface Business {
  id: string
  name: string
  currency: string
  role: string
  mobile_level: Level
  /** A reason code when the phone cannot be used for this business at all (for example a partner plan). */
  blocked: string | null
}

/** What the screens may know about the signed-in person. */
export interface SessionView {
  user: PhoneUser
  businesses: Business[]
  /** The business every request is for. null until the person has picked one. */
  org: Business | null
  level: Level
  locked: boolean
}

let passes: { access: string; refresh: string } | null = null
let view: SessionView | null = null
/** The business every request is for. Sent as X-Organisation-ID, never as a query value. */
let orgId: string | null = null
/** Goes up on every sign-in and wipe, so a late answer can never revive an old session. */
let generation = 0
/** Why the person was signed out without asking, shown once on the sign-in screen. */
let notice = ''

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
export const useLevel = (): Level => useSession()?.level ?? 'off'
export const useNotice = () => useSyncExternalStore(subscribe, () => notice)
export function clearNotice(): void {
  if (!notice) return
  notice = ''
  listeners.forEach((fn) => fn())
}

/** For the queue and the lock: who is signed in and for which business. */
export function currentScope(): { userId: string; orgId: string } | null {
  return view && orgId ? { userId: view.user.id, orgId } : null
}
export const currentUserId = (): string | null => view?.user.id ?? null
export const isSignedIn = (): boolean => passes !== null

export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly code = '') {
    super(message)
  }
}

const NO_CONNECTION = 'No connection. Check your internet and try again.'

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
  if (status === 429 && (!code || !message || /throttl/i.test(message))) {
    message = 'Too many tries. Please wait a little and try again.'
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
  method?: 'GET' | 'POST' | 'PATCH' | 'DELETE'
  body?: object
  params?: Record<string, string | number | undefined>
  /** One key per save attempt, the same key again on a retry. */
  idempotencyKey?: string
  /** Extra headers for this call only (for example when a waiting item was first saved). */
  headers?: Record<string, string>
}

async function send(path: string, opts: RequestOptions, anonymous = false): Promise<Response> {
  const query = Object.entries(opts.params ?? {})
    .filter(([, v]) => v !== undefined && v !== '')
    .map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`)
    .join('&')
  const headers: Record<string, string> = {}
  if (opts.body) headers['Content-Type'] = 'application/json'
  if (!anonymous && passes) {
    headers.Authorization = `Mobile ${passes.access}`
    if (orgId) headers['X-Organisation-ID'] = orgId
  }
  if (opts.idempotencyKey) headers['Idempotency-Key'] = opts.idempotencyKey
  Object.assign(headers, opts.headers)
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
    throw new ApiError(NO_CONNECTION, 0)
  } finally {
    clearTimeout(timer)
  }
}

async function answer<T>(res: Response): Promise<T> {
  let text: string
  try {
    text = await res.text()
  } catch {
    throw new ApiError(NO_CONNECTION, 0)
  }
  let body: unknown = null
  try { body = JSON.parse(text) } catch { body = null }
  if (!res.ok) throw readError(res.status, body)
  return body as T
}

// One renewal at a time: the server swaps the refresh pass and blocks the old one.
type Renewal = 'ok' | 'ended' | 'failed'
let renewing: Promise<Renewal> | null = null
function renew(): Promise<Renewal> {
  renewing ??= (async (): Promise<Renewal> => {
    const mine = generation
    if (!passes) return 'ended'
    let res: Response
    try {
      res = await send('/mobile/auth/refresh/', { method: 'POST', body: { refresh: passes.refresh } }, true)
    } catch {
      return 'failed'
    }
    if (mine !== generation) return 'ended'
    if (res.status === 400 || res.status === 401 || res.status === 403) {
      wipe('You were signed out. Please sign in again.')
      return 'ended'
    }
    if (!res.ok) return 'failed'
    let data: { tokens?: { access?: string; refresh?: string } }
    try { data = await res.json() } catch { return 'failed' }
    if (mine !== generation || !passes) return 'ended'
    const t = data.tokens
    if (!t?.access || !t.refresh) return 'failed'
    // The server has already swapped the refresh pass: the new one replaces the old one at once.
    passes = { access: t.access, refresh: t.refresh }
    return 'ok'
  })().finally(() => { renewing = null })
  return renewing
}

/** What a refusal from the phone gate means for the screens. */
function noteFailure(e: ApiError): void {
  if (!view || !view.org) return
  if (e.code === 'mobile_access_off') setLevel('off')
  else if (e.code === 'mobile_level_too_low' && view.level === 'full') setLevel('view')
  // Whatever the owner changed, ask the server for the real level now (not on the call that is failing).
  if (e.code === 'mobile_access_off' || e.code === 'mobile_level_too_low') setTimeout(() => void refreshAccess(), 0)
}

async function attempt<T>(path: string, opts: RequestOptions): Promise<T> {
  const mine = generation
  let res = await send(path, opts)
  if (res.status === 401 && mine === generation) {
    const renewed = await renew()
    if (renewed === 'ended') throw new ApiError('You were signed out. Please sign in again.', 401, 'mobile_session_ended')
    if (renewed === 'failed') throw new ApiError(NO_CONNECTION, 0)
    res = await send(path, opts)
  }
  try {
    return await answer<T>(res)
  } catch (e) {
    if (e instanceof ApiError) noteFailure(e)
    throw e
  }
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

/** The last good list for each address, kept in memory only, so a dropped connection still shows something. */
const lastGood = new Map<string, Page<unknown>>()

/** Some list endpoints are paged and some are plain arrays. */
export async function list<T>(path: string, params?: RequestOptions['params']): Promise<Page<T>> {
  // Same address and same real options give the same key, whatever order they were written in.
  const used = Object.entries(params ?? {}).filter(([, v]) => v !== undefined && v !== '').sort(([a], [b]) => (a < b ? -1 : 1))
  const cacheKey = `${orgId ?? ''} ${path} ${JSON.stringify(used)}`
  let data: Page<T> | T[] | null
  try {
    data = await request<Page<T> | T[] | null>(path, { params })
  } catch (e) {
    const kept = lastGood.get(cacheKey)
    if (e instanceof ApiError && e.status === 0 && kept) return kept as Page<T>
    throw e
  }
  const page: Page<T> | null = Array.isArray(data)
    ? { count: data.length, results: data }
    : data && Array.isArray(data.results) ? data : null
  if (!page) throw new ApiError('The answer from the server was not readable. Please try again.', 0)
  lastGood.set(cacheKey, page as Page<unknown>)
  return page
}

/** A call that needs no sign-in (forgot password). */
export async function anonymousPost<T>(path: string, body: object): Promise<T> {
  return answer<T>(await send(path, { method: 'POST', body }, true))
}

// ── Sign in ─────────────────────────────────────────────────────────────────
const DEVICE_KEY = 'audity.phone.device'

/** A random id for this install. Not secret. It lets the server replace this phone's older sign-in. */
function deviceId(): string {
  const saved = readText(DEVICE_KEY)
  if (saved && /^[A-Za-z0-9._:-]{8,64}$/.test(saved)) return saved
  const bytes = new Uint8Array(16)
  globalThis.crypto.getRandomValues(bytes)
  const id = 'd-' + Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
  writeText(DEVICE_KEY, id)
  return id
}

function deviceBlock() {
  const platform = Capacitor.getPlatform() === 'ios' ? 'ios' : 'android'
  return { device_id: deviceId(), name: platform === 'ios' ? 'iPhone' : 'Android phone', platform, app_version: APP_VERSION }
}

interface SignedIn {
  session_id: string
  tokens: { access: string; refresh: string }
  user: PhoneUser
  businesses: Business[]
}
interface LoginAnswer extends Partial<SignedIn> {
  mfa_required?: boolean
  mfa_token?: string
}

let pendingCode = ''

const usable = (b: Business) => !b.blocked && b.mobile_level !== 'off'

function open(data: LoginAnswer): void {
  const access = data.tokens?.access
  const refresh = data.tokens?.refresh
  if (!access || !refresh || !data.user) throw new ApiError('Sign in did not work. Please try again.', 0)
  const businesses = Array.isArray(data.businesses) ? data.businesses : []
  const ready = businesses.filter(usable)
  if (ready.length === 0) {
    throw new ApiError(
      'Phone access is switched off for you. Ask the business owner to switch it on in the Audity desktop app.',
      403, 'mobile_access_off')
  }
  generation += 1
  passes = { access, refresh }
  lastGood.clear()
  const org = ready.length === 1 ? ready[0] : null
  orgId = org?.id ?? null
  notice = ''
  publish({ user: data.user, businesses, org, level: org?.mobile_level ?? 'off', locked: false })
}

/** 'code' means the account has 2-step and verifyCode() must follow. */
export async function signIn(email: string, password: string): Promise<'done' | 'code'> {
  const data = await answer<LoginAnswer>(
    await send('/mobile/auth/login/', { method: 'POST', body: { email, password, device: deviceBlock() } }, true))
  if (data.mfa_required && data.mfa_token) {
    pendingCode = data.mfa_token
    return 'code'
  }
  open(data)
  return 'done'
}

export async function verifyCode(code: string): Promise<void> {
  const data = await answer<LoginAnswer>(
    await send('/mobile/auth/mfa/verify/', { method: 'POST', body: { mfa_token: pendingCode, code, device: deviceBlock() } }, true))
  pendingCode = ''
  open(data)
}

export function cancelCode(): void {
  pendingCode = ''
}

/** Pick the business to work in (when the person belongs to more than one usable business). */
export function chooseBusiness(id: string): void {
  if (!view) return
  const org = view.businesses.find((b) => b.id === id && usable(b))
  if (!org) return
  orgId = org.id
  lastGood.clear()
  publish({ ...view, org, level: org.mobile_level })
}

/** Go back to the business list (More > Change business). */
export function leaveBusiness(): void {
  if (!view) return
  orgId = null
  lastGood.clear()
  publish({ ...view, org: null, level: 'off' })
}

function setLevel(level: Level): void {
  if (!view || !view.org || view.level === level) return
  const org = { ...view.org, mobile_level: level }
  publish({ ...view, org, level, businesses: view.businesses.map((b) => (b.id === org.id ? org : b)) })
}

/** Ask the server what the owner allows now (the owner can change it any time). */
export async function refreshAccess(): Promise<void> {
  if (!view) return
  try {
    const me = await request<{ user: PhoneUser; businesses: Business[] }>('/mobile/me/')
    if (!view) return
    const org = view.org ? me.businesses.find((b) => b.id === view?.org?.id) ?? null : null
    publish({ ...view, user: me.user, businesses: me.businesses, org, level: org && usable(org) ? org.mobile_level : 'off' })
  } catch {
    // Offline or refused: the screen keeps what it knew.
  }
}

// ── Sign out and lock ───────────────────────────────────────────────────────
/** Things that must go when this phone signs out for good (the waiting list and the PIN). Set by queue.ts and pin.ts. */
const onWipe = new Set<() => void>()
export function registerWipe(fn: () => void): void { onWipe.add(fn) }

/** The one wipe: passes, the person, the waiting list, the PIN and the screen history. */
function wipe(why = ''): void {
  onWipe.forEach((fn) => { try { fn() } catch { /* a failed cleanup must not stop the sign-out */ } })
  generation += 1
  passes = null
  orgId = null
  pendingCode = ''
  lastGood.clear()
  notice = why
  window.history.replaceState(null, '')
  publish(null)
}

/** Sign out of this phone. A phone that cannot reach the server is wiped all the same. */
export async function signOut(): Promise<void> {
  try {
    await request('/mobile/auth/logout/', { method: 'POST' })
  } catch {
    // Server not reachable, or the pass had already ended: this phone is wiped all the same.
  } finally {
    wipe()
  }
}

/** Sign out every phone of this person, this one included. Fails loudly if the server cannot be reached. */
export async function signOutEverywhere(): Promise<void> {
  await request('/mobile/sessions/revoke-all/', { method: 'POST' })
  wipe()
}

/** After the server closed the account: nothing left to ask it. */
export function forgetEverything(why = ''): void {
  wipe(why)
}

/** After 5 wrong PIN tries or a lost PIN: the phone signs out and says why. */
export async function signOutBecause(why: string): Promise<void> {
  await signOut()
  notice = why
  listeners.forEach((fn) => fn())
}

export function lock(): void {
  if (view && !view.locked) publish({ ...view, locked: true })
}

/** Called only after the PIN (or fingerprint) was checked. */
export function unlock(): void {
  if (view?.locked) publish({ ...view, locked: false })
}

// ── The phone's own account calls ───────────────────────────────────────────
export interface PhoneSessionRow {
  id: string
  device_name: string
  platform: string
  app_version: string
  signed_in_at: string
  last_used_at: string | null
  is_this_phone: boolean
}

export const listMyPhones = () => request<{ results: PhoneSessionRow[] }>('/mobile/sessions/')
export const signOutPhone = (id: string) => request(`/mobile/sessions/${id}/`, { method: 'DELETE' })

export interface PlanStatus {
  plan_name: string
  state: string
  is_active: boolean
  ends_on: string | null
  message: string
}
export const loadPlan = () => request<PlanStatus>('/mobile/plan/')

/** For tests only: the level the screens would see. */
export const __peek = (): Level | undefined => view?.level

/** For tests only: put the module back to a clean start. */
export function __resetForTests(): void {
  passes = null
  view = null
  orgId = null
  generation += 1
  notice = ''
  pendingCode = ''
  renewing = null
  lastGood.clear()
}
