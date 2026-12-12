/**
 * A save the server takes too long to answer is queued and replayed. The replay
 * must carry the SAME Idempotency-Key as the first attempt, or the server saves
 * it twice. Runs through the real api client and sync engine.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const { stores } = vi.hoisted(() => ({ stores: new Map<string, Map<string, any>>() }))

vi.mock('idb', () => ({
  openDB: vi.fn(async (name: string) => {
    if (!stores.has(name)) stores.set(name, new Map())
    const store = stores.get(name)!
    const keyOf = (v: any) => v._key ?? v.id ?? v.key
    return {
      close: () => {},
      getAll: async () => [...store.values()],
      getAllFromIndex: async (_s: string, _i: string, [o, t]: [string, string]) =>
        [...store.values()].filter((v) => v._orgId === o && v._entityType === t),
      get: async (_s: string, k: string) => store.get(k),
      put: async (_s: string, v: any) => { store.set(keyOf(v), v) },
      delete: async (_s: string, k: string) => { store.delete(k) },
      clear: async () => { store.clear() },
      transaction: () => ({
        store: { put: (v: any) => { store.set(keyOf(v), v) }, delete: (k: string) => { store.delete(k) } },
        done: Promise.resolve(),
      }),
      objectStoreNames: { contains: () => true },
    }
  }),
}))
vi.mock('@/lib/dialog', () => ({ alertDialog: vi.fn(async () => {}) }))
vi.mock('@/lib/analytics', () => ({ resetAnalytics: vi.fn(), identifyUser: vi.fn() }))

import { AxiosError } from 'axios'
import { api, salesApi } from '@/services/api'
import { syncEngine } from '@/lib/syncEngine'
import { retryPendingWipe } from '@/lib/localDataGuard'
import { useAuthStore } from '@/store/authStore'

const org1 = { id: 'org-1', name: 'One', slug: 'one', account_type: 'business', currency: 'NGN', country: 'NG' }
const signIn = (id: string) => useAuthStore.getState().initSession(
  { id, email: `${id}@example.com`, first_name: 'A', last_name: 'B', phone: '', is_verified: true } as any,
  { access: 'a.b.c', refresh: 'r' } as any, org1 as any, [org1] as any,
)
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))
const queued = () => [...(stores.get('audity-sync-queue')?.values() ?? [])]

/** Every write that left the device, with the key it carried. */
let sent: { url: string; key?: string; retry?: string }[] = []
let wireUp = false

beforeEach(async () => {
  Object.defineProperty(navigator, 'onLine', { value: true, configurable: true })
  sent = []
  wireUp = false
  ;(api.defaults as any).adapter = async (config: any) => {
    if (config.method !== 'get') {
      sent.push({ url: config.url, key: config.headers['Idempotency-Key'], retry: config.headers['X-Offline-Retry'] })
    }
    // Until the wire is up, the server gets the request but never answers in time.
    if (!wireUp) throw new AxiosError('timeout of 10000ms exceeded', 'ECONNABORTED', config, null, undefined)
    return { data: { id: 'server-id' }, status: 201, statusText: 'Created', headers: {}, config }
  }
  await retryPendingWipe()
  stores.forEach((m) => m.clear())
  localStorage.clear()
  useAuthStore.getState().clearSession()
  signIn('owner')
  await sleep(50)
})

async function sendThenReplay(send: () => Promise<unknown>) {
  await send()
  await sleep(100)
  wireUp = true
  await syncEngine.flush()
}

describe('a replayed save carries the key of the first attempt', () => {
  it.each([
    ['invoice', () => api.post('/sales/invoices/', { lines: [] })],
    ['invoice with the screen\'s own key', () => salesApi.create({ lines: [] }, 'screen-key-1')],
    ['payment', () => salesApi.pay('0b0e7c9e-1111-4111-8111-111111111111', { amount: '5000' })],
    ['expense', () => api.post('/expenses/', { amount: '100' })],
    ['edit', () => api.patch('/customers/0b0e7c9e-1111-4111-8111-111111111111/', { name: 'x' })],
  ])('%s', async (_name, send) => {
    await sendThenReplay(send)
    expect(sent.length).toBe(2)
    expect(sent[0].key).toBeTruthy()
    expect(sent[1].retry).toBe('1')
    expect(sent[1].key).toBe(sent[0].key)
    expect(queued().length).toBe(0)
  })

  it('keeps a caller-supplied key as it is', async () => {
    await sendThenReplay(() => salesApi.create({ lines: [] }, 'screen-key-1'))
    expect(sent.map((s) => s.key)).toEqual(['screen-key-1', 'screen-key-1'])
  })

  it('gives two separate saves two different keys', async () => {
    wireUp = true
    await api.post('/expenses/', { amount: '100' })
    await api.post('/expenses/', { amount: '100' })
    expect(sent[0].key).not.toBe(sent[1].key)
  })

  it('also keys a save made while already offline', async () => {
    Object.defineProperty(navigator, 'onLine', { value: false, configurable: true })
    await api.post('/expenses/', { amount: '100' })
    await sleep(100)
    expect(queued()[0].idempotencyKey).toBeTruthy()
  })

  it('gives an item queued by an older version one stable key across replays', async () => {
    await syncEngine.enqueue({ method: 'post', url: '/expenses/', data: '{"amount":"1"}' })
    const id = queued()[0].id
    await syncEngine.flush() // times out: stays pending
    wireUp = true
    await syncEngine.flush()
    expect(sent.map((s) => s.key)).toEqual([id, id])
  })
})
