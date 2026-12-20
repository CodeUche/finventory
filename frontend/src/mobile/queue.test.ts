import { beforeEach, describe, expect, it, vi } from 'vitest'
import { BIZ, fakeFetch, reply, signedIn, USER } from './testkit'
import * as session from './session'
import * as queue from './queue'

const SALE = '/sales/invoices/'
const PAY = '/sales/invoices/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/pay/'
const spec = (key: string, path = SALE) => ({ key, path, body: { n: key }, title: 'New sale', detail: 'x' })

async function signedInSession(handler?: Parameters<typeof fakeFetch>[0]) {
  const calls = fakeFetch((c) => {
    if (c.url === '/mobile/auth/login/') return reply(200, signedIn())
    return handler ? handler(c) : reply(201, { id: 'inv1', total_amount: '3225.00' })
  })
  await session.signIn(USER.email, 'x'.repeat(10))
  return calls
}

beforeEach(() => {
  session.__resetForTests()
  window.localStorage.clear()
  vi.unstubAllGlobals()
  queue.__reloadFromStorage()
})

describe('waiting-to-send list', () => {
  it('sends straight away when online and leaves nothing waiting', async () => {
    const calls = await signedInSession()
    const r = await queue.submit<{ id: string }>(spec('k1'))
    expect(r).toEqual({ state: 'sent', data: { id: 'inv1', total_amount: '3225.00' } })
    expect(queue.queuedItems()).toHaveLength(0)
    const sent = calls.filter((c) => c.url === SALE)
    expect(sent).toHaveLength(1)
    expect(sent[0].headers['Idempotency-Key']).toBe('k1')
  })

  it('keeps a sale when offline and sends it later with the SAME key, exactly once', async () => {
    let online = false
    const calls = await signedInSession(() => {
      if (!online) throw new TypeError('network')
      return reply(201, { id: 'inv1', total_amount: '3225.00' })
    })
    const r = await queue.submit(spec('k-offline'))
    expect(r).toEqual({ state: 'queued', why: 'offline' })
    expect(queue.queuedItems().map((i) => i.id)).toEqual(['k-offline'])
    online = true
    const out = await queue.flushQueue()
    expect(out).toEqual({ sent: 1, failed: 0 })
    expect(queue.queuedItems()).toHaveLength(0)
    const posts = calls.filter((c) => c.url === SALE)
    expect(posts.map((c) => c.headers['Idempotency-Key'])).toEqual(['k-offline', 'k-offline'])
    // A second flush finds nothing and sends nothing.
    await queue.flushQueue()
    expect(calls.filter((c) => c.url === SALE)).toHaveLength(2)
  })

  it('never double sends when two flushes (or a flush and a save) overlap', async () => {
    let online = false
    let resolve: (r: Response) => void = () => undefined
    const calls = await signedInSession(() => {
      if (!online) throw new TypeError('network')
      return new Promise<Response>((res) => { resolve = () => res(reply(201, { id: 'x' })) })
    })
    await queue.submit(spec('k-same'))
    online = true
    const before = calls.filter((c) => c.url === SALE).length
    const a = queue.flushQueue()
    const b = queue.flushQueue()
    const c = queue.submit(spec('k-same'))       // the form retrying the same attempt at the same moment
    await vi.waitFor(() => expect(calls.filter((x) => x.url === SALE).length).toBe(before + 1))
    resolve(reply(201))
    await Promise.all([a, b, c])
    expect(calls.filter((x) => x.url === SALE).length).toBe(before + 1)
    expect(queue.queuedItems()).toHaveLength(0)
  })

  it('survives the app being killed: a fresh start reads the list from the phone and keeps the key', async () => {
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-kill'))
    // "Kill": forget everything in memory, keep what is on the phone.
    session.__resetForTests()
    queue.__reloadFromStorage()
    expect(queue.queuedItems()).toHaveLength(0)        // nobody signed in, so nothing is shown or sent
    const calls = fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, signedIn()) : reply(201, { id: 'inv9' }))
    await session.signIn(USER.email, 'x'.repeat(10))
    expect(queue.queuedItems().map((i) => i.id)).toEqual(['k-kill'])
    await queue.flushQueue()
    const post = calls.find((c) => c.url === SALE)!
    expect(post.headers['Idempotency-Key']).toBe('k-kill')
    expect(post.body).toEqual({ n: 'k-kill' })
    expect(queue.queuedItems()).toHaveLength(0)
  })

  it('does not send one person\'s items for another person or business', async () => {
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-ada'))
    session.__resetForTests()
    queue.__reloadFromStorage()
    const calls = fakeFetch((c) => c.url === '/mobile/auth/login/'
      ? reply(200, { ...signedIn(), user: { ...USER, id: 'someone-else' } }) : reply(201, {}))
    await session.signIn('other@example.com', 'x'.repeat(10))
    await queue.flushQueue()
    expect(calls.filter((c) => c.url === SALE)).toHaveLength(0)
    expect(queue.queuedItems()).toHaveLength(0)
  })

  it('throws a clear refusal and leaves nothing waiting', async () => {
    await signedInSession(() => reply(422, { error: { code: 'exceeds_balance', message: 'The payment is more than the balance of 1,000.00.' } }))
    await expect(queue.submit(spec('k-no', PAY))).rejects.toMatchObject({ code: 'exceeds_balance' })
    expect(queue.queuedItems()).toHaveLength(0)
  })

  it('marks a refused item as not sent, keeps the plain message, and lets the person try again', async () => {
    let answer = 0
    await signedInSession(() => {
      if (answer === 0) throw new TypeError('network')
      return answer === 1 ? reply(422, { error: { code: 'period_locked', message: 'This month is closed. Ask your accountant to use the desktop app.' } }) : reply(201, { id: 'ok' })
    })
    await queue.submit(spec('k-closed'))
    answer = 1
    expect(await queue.flushQueue()).toEqual({ sent: 0, failed: 1 })
    const item = queue.queuedItems()[0]
    expect(item.state).toBe('failed')
    expect(item.error).toBe('This month is closed. Ask your accountant to use the desktop app.')
    answer = 2
    expect(await queue.retryItem('k-closed')).toEqual({ sent: 1, failed: 0 })
    expect(queue.queuedItems()).toHaveLength(0)
  })

  it('keeps an item waiting while the server is busy, and gives up kindly after many tries', async () => {
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-busy'))
    fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, signedIn()) : reply(503, { detail: 'down' }))
    for (let i = 0; i < 7; i += 1) await queue.flushQueue()
    expect(queue.queuedItems()[0].state).toBe('waiting')
    await queue.flushQueue()
    expect(queue.queuedItems()[0].state).toBe('failed')
    expect(queue.queuedItems()[0].error).toMatch(/many tries/)
  })

  it('sends the time it was saved (UTC) with every waiting item, and an item just under 72 hours still goes', async () => {
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-hdr'))
    const raw = JSON.parse(window.localStorage.getItem('audity.phone.queue.v1') ?? '[]')
    const saved = Date.now() - 71 * 3600 * 1000
    raw[0].createdAt = saved
    window.localStorage.setItem('audity.phone.queue.v1', JSON.stringify(raw))
    queue.__reloadFromStorage()
    const calls = fakeFetch(() => reply(201, { id: 'x' }))
    expect(await queue.flushQueue()).toEqual({ sent: 1, failed: 0 })
    expect(calls.find((c) => c.url === SALE)!.headers['X-Client-Created-At']).toBe(new Date(saved).toISOString())
  })

  it('shows the server words for a stale request and marks the item Not sent', async () => {
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-stale'))
    fakeFetch(() => reply(422, { error: { code: 'stale_offline_request', message: 'This was saved more than 72 hours ago and cannot be sent.' } }))
    expect(await queue.flushQueue()).toEqual({ sent: 0, failed: 1 })
    expect(queue.queuedItems()[0]).toMatchObject({ state: 'failed', error: 'This was saved more than 72 hours ago and cannot be sent.' })
  })

  it('only lets a sale or a payment wait', async () => {
    await signedInSession()
    for (const path of ['/customers/', '/expenses/', '/sales/invoices/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/void/', '/inventory/products/']) {
      await expect(queue.submit(spec('k-bad', path))).rejects.toBeTruthy()
    }
    expect(queue.queuedItems()).toHaveLength(0)
    expect(queue.kindForPath(SALE)).toBe('sale')
    expect(queue.kindForPath(PAY)).toBe('payment')
  })

  it('removes a person\'s items when their account is closed', async () => {
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-del'))
    queue.clearQueueFor(USER.id)
    expect(queue.queuedItems()).toHaveLength(0)
    expect(JSON.parse(window.localStorage.getItem('audity.phone.queue.v1') ?? '[]')).toEqual([])
  })

  it('wipes the list when the server ends the sign-in, and when the person signs out', async () => {
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-ended'))
    fakeFetch(() => reply(401, {}))
    expect(await queue.flushQueue()).toEqual({ sent: 0, failed: 0 })
    expect(session.isSignedIn()).toBe(false)
    expect(JSON.parse(window.localStorage.getItem('audity.phone.queue.v1') ?? '[]')).toEqual([])
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-out'))
    expect(queue.unsentCount(USER.id)).toBe(1)
    await session.signOut()
    expect(queue.unsentCount(USER.id)).toBe(0)
  })

  it('keeps the list when the app only locks', async () => {
    await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-lock'))
    session.lock()
    expect(queue.unsentCount(USER.id)).toBe(1)
  })

  it('never sends an item older than 72 hours and offers only Remove', async () => {
    const calls = await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-old'))
    const raw = JSON.parse(window.localStorage.getItem('audity.phone.queue.v1') ?? '[]')
    raw[0].createdAt = Date.now() - (72 * 3600 * 1000 + 1000)
    window.localStorage.setItem('audity.phone.queue.v1', JSON.stringify(raw))
    queue.__reloadFromStorage()
    calls.length = 0
    const send = fakeFetch(() => reply(201, { id: 'x' }))
    expect(await queue.flushQueue()).toEqual({ sent: 0, failed: 1 })
    expect(send.filter((c) => c.url === SALE)).toHaveLength(0)
    const item = queue.queuedItems()[0]
    expect(item).toMatchObject({ state: 'failed', expired: true, error: 'Not sent: saved more than 3 days ago, check the Audity desktop app.' })
    await queue.retryItem('k-old')
    expect(send.filter((c) => c.url === SALE)).toHaveLength(0)
  })
})

describe('the key is made once per attempt', () => {
  it('uses the one key for the first send and every retry', async () => {
    const calls = await signedInSession(() => { throw new TypeError('network') })
    await queue.submit(spec('k-once'))
    await queue.submit(spec('k-once'))
    await queue.flushQueue()
    const keys = new Set(calls.filter((c) => c.url === SALE).map((c) => c.headers['Idempotency-Key']))
    expect([...keys]).toEqual(['k-once'])
    expect(queue.queuedItems()).toHaveLength(1)
    void BIZ
  })
})
