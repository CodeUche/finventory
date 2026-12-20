import { describe, expect, it, vi } from 'vitest'
import { isLiveStatusUrl } from '@/lib/liveGets'
import { api } from '@/services/api'

// A saved, fresh "pending" answer exists for every address.
vi.mock('@/lib/offlineCache', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  offlineCache: {
    get: vi.fn(async (url: string) => ({ key: url, url, data: { status: 'pending' }, cachedAt: Date.now() })),
    set: vi.fn(async () => {}),
    expirePrefix: vi.fn(async () => {}),
  },
}))

describe('payment status checks are never served from the 5 minute cache', () => {
  it('recognises the payment check address', () => {
    expect(isLiveStatusUrl('/subscriptions/check-payment/')).toBe(true)
    expect(isLiveStatusUrl('/subscriptions/check-payment/?reference=SUB-1')).toBe(true)
    expect(isLiveStatusUrl('/subscriptions/current/')).toBe(false)
    expect(isLiveStatusUrl(undefined)).toBe(false)
  })

  it('never keeps the list of a person\'s signed-in phones', () => {
    expect(isLiveStatusUrl('/mobile/access/3f2a-1/sessions/')).toBe(true)
    expect(isLiveStatusUrl('/mobile/access/')).toBe(false)
    expect(isLiveStatusUrl('/mobile/access/3f2a-1/')).toBe(false)
  })

  it('goes to the server even when a fresh "pending" answer is saved', async () => {
    let reachedServer = 0
    const res = await api.get('/subscriptions/check-payment/', {
      params: { reference: 'SUB-1' },
      adapter: async (config) => {
        reachedServer += 1
        return { data: { status: 'success' }, status: 200, statusText: 'OK', headers: {}, config }
      },
    })
    expect(reachedServer).toBe(1)
    expect(res.data.status).toBe('success')
  })

  it('still serves other pages from the saved copy (the fix is only for payment checks)', async () => {
    let reachedServer = 0
    const res = await api.get('/subscriptions/current/', {
      adapter: async (config) => {
        reachedServer += 1
        return { data: { fresh: true }, status: 200, statusText: 'OK', headers: {}, config }
      },
    })
    expect(reachedServer).toBe(0)
    expect(res.data.status).toBe('pending')
  })
})
