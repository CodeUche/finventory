/**
 * Screens and caches around offline saves, through the real api client:
 *  - sending a message offline shows it as pending (it used to crash the page);
 *  - saving a team member's permissions makes the next team list ask the server;
 *  - uploads and answer-only requests are never reported as "saved offline".
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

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
import { api, teamApi } from '@/services/api'
import { retryPendingWipe } from '@/lib/localDataGuard'
import { useAuthStore } from '@/store/authStore'
import MessagesPage from '@/pages/messaging/MessagesPage'

const org1 = { id: 'org-1', name: 'One', slug: 'one', account_type: 'business', currency: 'NGN', country: 'NG' }
const CONV = '0b0e7c9e-1111-4111-8111-111111111111'
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))
const queued = () => [...(stores.get('audity-sync-queue')?.values() ?? [])]
const online = (v: boolean) => Object.defineProperty(navigator, 'onLine', { value: v, configurable: true })

let reads: string[] = []

beforeEach(async () => {
  online(true)
  reads = []
  ;(api.defaults as any).adapter = async (config: any) => {
    if (!navigator.onLine) throw new AxiosError('Network Error', 'ERR_NETWORK', config, null, undefined)
    const url: string = config.url
    if (config.method === 'get') reads.push(url)
    let data: unknown = { results: [] }
    if (url === '/messaging/conversations/') {
      data = [{
        id: CONV, participants: [{ user: 'owner', role: 'member' }, { user: 'u2', role: 'member', user_full_name: 'Bola' }],
        unread_count: 0, last_message_preview: '', last_seq: 0,
      }]
    }
    return { data, status: 200, statusText: 'OK', headers: {}, config }
  }
  await retryPendingWipe()
  stores.forEach((m) => m.clear())
  localStorage.clear()
  useAuthStore.getState().clearSession()
  useAuthStore.getState().initSession(
    { id: 'owner', email: 'o@example.com', first_name: 'A', last_name: 'B', phone: '', is_verified: true } as any,
    { access: 'a.b.c', refresh: 'r' } as any, org1 as any, [org1] as any,
  )
  await sleep(50)
  window.HTMLElement.prototype.scrollTo = () => {}
})

describe('a change to one record', () => {
  it.each([
    `/bills/${CONV}/approve/`,
    `/bills/${CONV}/pay/`,
    `/sales/invoices/${CONV}/void/`,
    `/quotes/${CONV}/accept/`,
    `/customers/${CONV}/store-credit/topups/`,
  ])('%s makes the list read the server again', async (url) => {
    const list = url.slice(0, url.indexOf(CONV))
    const listReads = () => reads.filter((u) => u === list).length
    await api.get(list, { params: { page: 1 } }); await sleep(50)
    await api.get(list, { params: { page: 1 } }); await sleep(50)
    expect(listReads()).toBe(1)
    await api.post(url, {})
    await api.get(list, { params: { page: 1 } })
    expect(listReads()).toBe(2)
  })
})

describe('saving permissions', () => {
  it('makes the next team list come from the server, not the 5 minute cache', async () => {
    const listReads = () => reads.filter((u) => u === '/tenancy/memberships/').length
    await teamApi.members(); await sleep(50)
    await teamApi.members(); await sleep(50)
    expect(listReads()).toBe(1) // served from the cache
    await teamApi.setPermissions(CONV, [{ module: 'sales', access_level: 'view' }])
    await teamApi.members()
    expect(listReads()).toBe(2)
  })
})

// The offline tests come last: once the api client has seen an outage it stays offline until a
// real request succeeds.
describe('sending a message offline', () => {
  it('keeps the page up and shows the message as pending, also after reopening', async () => {
    const open = () => render(<MemoryRouter initialEntries={[`/messages?c=${CONV}`]}><MessagesPage /></MemoryRouter>)
    const first = open()
    const box = await screen.findByPlaceholderText('Type a message…')
    online(false)
    fireEvent.change(box, { target: { value: 'See you at nine' } })
    fireEvent.click(screen.getByLabelText('Send message'))
    expect(await screen.findByText('See you at nine', {}, { timeout: 8000 })).toBeTruthy()
    expect(await screen.findByText(/Pending: will send/, {}, { timeout: 8000 })).toBeInTheDocument()
    await waitFor(() => expect(queued().length).toBeGreaterThan(0))

    first.unmount()
    online(true)
    open()
    expect(await screen.findByText('See you at nine', {}, { timeout: 8000 })).toBeTruthy()
    expect(screen.getAllByText('See you at nine')).toHaveLength(1)
  })
})

describe('what must not be queued', () => {
  beforeEach(() => online(false))

  it('fails a file upload instead of pretending it was saved', async () => {
    const form = new FormData()
    form.append('file', new Blob(['x']), 'a.txt')
    await expect(api.post('/expenses/', form)).rejects.toBeTruthy()
    await sleep(50)
    expect(queued()).toHaveLength(0)
  })

  it.each(['/ai/chat/', '/tax/configs/vat_report/', '/messaging/conversations/get_or_create_direct/'])(
    'fails %s, whose whole point is the answer', async (url) => {
      await expect(api.post(url, {})).rejects.toBeTruthy()
      await sleep(50)
      expect(queued()).toHaveLength(0)
    })
})
