import { beforeEach, describe, expect, it, vi } from 'vitest'
import { BIZ, fakeFetch, reply, signedIn } from './testkit'
import * as session from './session'

beforeEach(() => {
  session.__resetForTests()
  window.localStorage.clear()
  vi.unstubAllGlobals()
})

describe('phone sign in', () => {
  it('uses the phone server, sends the device block and picks the only business', async () => {
    const calls = fakeFetch(() => reply(200, signedIn()))
    expect(await session.signIn('ada@example.com', 'secret-pass')).toBe('done')
    expect(calls[0].url).toBe('/mobile/auth/login/')
    expect(calls[0].method).toBe('POST')
    const body = calls[0].body as { email: string; device: { device_id: string; platform: string; app_version: string } }
    expect(body.email).toBe('ada@example.com')
    expect(body.device.device_id).toMatch(/^[A-Za-z0-9._:-]{8,64}$/)
    expect(body.device.platform).toBe('android')
    expect(body.device.app_version).toMatch(/^\d+\.\d+\.\d+/)
    expect(calls[0].headers.Authorization).toBeUndefined()
  })

  it('keeps the same device id between sign-ins', async () => {
    const calls = fakeFetch(() => reply(200, signedIn()))
    await session.signIn('a@b.co', 'x'.repeat(10))
    session.__resetForTests()
    await session.signIn('a@b.co', 'x'.repeat(10))
    const ids = calls.map((c) => (c.body as { device: { device_id: string } }).device.device_id)
    expect(ids[0]).toBe(ids[1])
  })

  it('asks for the 2-step code and then sends it with the device', async () => {
    const calls = fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, { mfa_required: true, mfa_token: 'M1' }) : reply(200, signedIn()))
    expect(await session.signIn('a@b.co', 'password-1')).toBe('code')
    await session.verifyCode('123456')
    expect(calls[1].url).toBe('/mobile/auth/mfa/verify/')
    expect(calls[1].body).toMatchObject({ mfa_token: 'M1', code: '123456' })
  })

  it('refuses a person whose businesses are all switched off', async () => {
    fakeFetch(() => reply(200, signedIn([{ ...BIZ, mobile_level: 'off' }])))
    await expect(session.signIn('a@b.co', 'x'.repeat(10))).rejects.toMatchObject({ code: 'mobile_access_off' })
  })

  it('makes the person pick when there are two usable businesses', async () => {
    const two = { ...BIZ, id: '22222222-2222-4222-8222-222222222222', name: 'Second', mobile_level: 'view' }
    const calls = fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, signedIn([BIZ, two])) : reply(200, { results: [], count: 0 }))
    await session.signIn('a@b.co', 'x'.repeat(10))
    expect(session.currentScope()).toBeNull()
    session.chooseBusiness(two.id)
    expect(session.currentScope()?.orgId).toBe(two.id)
    await session.list('/customers/')
    const last = calls[calls.length - 1]
    expect(last.headers['X-Organisation-ID']).toBe(two.id)
    expect(last.headers.Authorization).toBe('Mobile A1')
  })

  it('shows the server words when the password is wrong', async () => {
    fakeFetch(() => reply(401, { error: { code: 'invalid_credentials', message: 'Invalid email or password.', detail: null } }))
    await expect(session.signIn('a@b.co', 'bad')).rejects.toMatchObject({ status: 401, message: 'Invalid email or password.' })
  })
})

describe('renewing the passes', () => {
  async function signedInSession() {
    const calls = fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      return reply(200, { ok: true })
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    return calls
  }

  it('renews on a 401, swaps the refresh pass and retries once', async () => {
    let first = true
    const calls = fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      if (c.url === '/mobile/auth/refresh/') return reply(200, { tokens: { access: 'A2', refresh: 'R2' } })
      if (first) { first = false; return reply(401, { error: { code: 'mobile_pass_invalid', message: 'Invalid or expired phone pass.' } }) }
      return reply(200, { results: [], count: 0 })
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    await session.list('/customers/')
    const refresh = calls.find((c) => c.url === '/mobile/auth/refresh/')!
    expect(refresh.body).toEqual({ refresh: 'R1' })
    expect(refresh.headers.Authorization).toBeUndefined()
    expect(calls[calls.length - 1].headers.Authorization).toBe('Mobile A2')
    // The next renewal must use the NEW refresh pass, never the old one.
    first = true
    await session.list('/customers/', { page: 2 })
    const second = calls.filter((c) => c.url === '/mobile/auth/refresh/')[1]
    expect(second.body).toEqual({ refresh: 'R2' })
  })

  it('renews only once when several calls fail together', async () => {
    let n = 0
    const calls = fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      if (c.url === '/mobile/auth/refresh/') return reply(200, { tokens: { access: 'A2', refresh: 'R2' } })
      if (c.headers.Authorization === 'Mobile A1') { n += 1; return reply(401, {}) }
      return reply(200, { results: [], count: 0 })
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    await Promise.all([session.list('/customers/'), session.list('/inventory/products/'), session.list('/sales/invoices/')])
    expect(n).toBe(3)
    expect(calls.filter((c) => c.url === '/mobile/auth/refresh/')).toHaveLength(1)
  })

  it('signs the person out with a reason when the refresh pass is refused', async () => {
    fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      if (c.url === '/mobile/auth/refresh/') return reply(401, { error: { code: 'mobile_session_ended', message: 'x' } })
      return reply(401, {})
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    await expect(session.list('/customers/')).rejects.toMatchObject({ code: 'mobile_session_ended' })
    expect(session.isSignedIn()).toBe(false)
  })

  it('stays signed in and says "no connection" when the renewal cannot reach the server', async () => {
    fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      if (c.url === '/mobile/auth/refresh/') throw new TypeError('network')
      return reply(401, {})
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    await expect(session.request('/customers/', { method: 'POST', body: {} })).rejects.toMatchObject({ status: 0 })
    expect(session.isSignedIn()).toBe(true)
  })

  it('never repeats a save by itself', async () => {
    const calls = await signedInSession()
    calls.length = 0
    fakeFetch((c) => { calls.push(c); throw new TypeError('network') })
    await expect(session.request('/sales/invoices/', { method: 'POST', body: { a: 1 }, idempotencyKey: 'k1' })).rejects.toMatchObject({ status: 0 })
    expect(calls).toHaveLength(1)
  })
})

describe('what the owner allows', () => {
  it('moves to View when the server says the level is too low, and to Off when access is switched off', async () => {
    let code = 'mobile_level_too_low'
    fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, signedIn()) : reply(403, { error: { code, message: 'no' } }))
    await session.signIn('a@b.co', 'x'.repeat(10))
    await expect(session.request('/sales/invoices/', { method: 'POST', body: {} })).rejects.toBeTruthy()
    await vi.waitFor(() => expect(readLevel()).toBe('view'))
    code = 'mobile_access_off'
    await expect(session.request('/sales/invoices/')).rejects.toBeTruthy()
    expect(readLevel()).toBe('off')
  })
})

const readLevel = () => session.__peek()

describe('signing out', () => {
  it('sign out everywhere calls the server first and stays signed in if it cannot', async () => {
    fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      throw new TypeError('network')
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    await expect(session.signOutEverywhere()).rejects.toMatchObject({ status: 0 })
    expect(session.isSignedIn()).toBe(true)
  })

  it('sign out everywhere wipes this phone once the server agrees', async () => {
    const calls = fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, signedIn()) : reply(200, { signed_out: 2 }))
    await session.signIn('a@b.co', 'x'.repeat(10))
    await session.signOutEverywhere()
    expect(calls[calls.length - 1].url).toBe('/mobile/sessions/revoke-all/')
    expect(session.isSignedIn()).toBe(false)
  })

  it('plain sign out wipes even when the server cannot be reached', async () => {
    fakeFetch((c) => { if (c.url === '/mobile/auth/login/') return reply(200, signedIn()); throw new TypeError('network') })
    await session.signIn('a@b.co', 'x'.repeat(10))
    await session.signOut()
    expect(session.isSignedIn()).toBe(false)
  })
})

describe('lists on a dropped connection', () => {
  it('serves the last good list from memory', async () => {
    let online = true
    fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      if (!online) throw new TypeError('network')
      return reply(200, { count: 1, results: [{ id: 'p1' }] })
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    await session.list('/inventory/products/', { slim: '1' })
    online = false
    const page = await session.list('/inventory/products/', { slim: '1' })
    expect(page.results).toEqual([{ id: 'p1' }])
    await expect(session.list('/inventory/products/', { slim: '2' })).rejects.toMatchObject({ status: 0 })
  })
})

describe('owner changes the level while the phone is open', () => {
  it('follows the server down to View and back up from Off', async () => {
    let level = 'full'
    fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      if (c.url === '/mobile/me/') return reply(200, { user: signedIn().user, businesses: [{ ...BIZ, mobile_level: level }] })
      return reply(200, {})
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    expect(session.__peek()).toBe('full')
    level = 'view'
    await session.refreshAccess()
    expect(session.__peek()).toBe('view')
    level = 'off'
    await session.refreshAccess()
    expect(session.__peek()).toBe('off')
    level = 'full'
    await session.refreshAccess()
    expect(session.__peek()).toBe('full')
  })

  it('looks again straight after a level refusal', async () => {
    let level = 'full'
    const calls = fakeFetch((c) => {
      if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
      if (c.url === '/mobile/me/') return reply(200, { user: signedIn().user, businesses: [{ ...BIZ, mobile_level: level }] })
      return reply(403, { error: { code: 'mobile_level_too_low', message: 'no' } })
    })
    await session.signIn('a@b.co', 'x'.repeat(10))
    level = 'view'
    await expect(session.request('/sales/invoices/', { method: 'POST', body: {} })).rejects.toBeTruthy()
    await vi.waitFor(() => expect(calls.some((c) => c.url === '/mobile/me/')).toBe(true))
    expect(session.__peek()).toBe('view')
  })
})
