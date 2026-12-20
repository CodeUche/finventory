import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { fakeFetch, reply, signedIn, USER } from './testkit'
import * as session from './session'
import * as pin from './pin'
import * as queue from './queue'
import { confirmItsYou, finishPinAsk } from './guard'
import { clearClipboardLater, receiptText } from './receipt'
import { SignOutButton } from './screens/SignOutButton'
import type { PhoneInvoice } from '@/types/phone'

beforeEach(async () => {
  session.__resetForTests()
  window.localStorage.clear()
  vi.unstubAllGlobals()
  queue.__reloadFromStorage()
})
afterEach(() => { vi.useRealTimers() })

async function signedInWithPin() {
  fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, signedIn()) : reply(200, { signed_out: 1 }))
  await session.signIn(USER.email, 'x'.repeat(10))
  await pin.setPin(USER.id, '582913')
}

describe('PIN again before money actions', () => {
  it('lets it through inside 60 seconds and asks after that', async () => {
    await signedInWithPin()
    expect(await confirmItsYou('Save a sale')).toBe(true)
    const t = Date.now()
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(t + 61_000)
    const answer = confirmItsYou('Save a sale')
    await Promise.resolve()
    finishPinAsk(false)
    expect(await answer).toBe(false)
    const again = confirmItsYou('Record a payment')
    await Promise.resolve()
    // A right PIN refreshes the clock, so the next action passes without asking.
    finishPinAsk(true)
    expect(await again).toBe(true)
  })

  it('shares the 5-try limit with the lock screen', async () => {
    await signedInWithPin()
    for (let i = 0; i < 4; i += 1) expect(await pin.checkPin(USER.id, '999111')).toMatchObject({ ok: false })
    const last = await pin.checkPin(USER.id, '999111')
    expect(last).toMatchObject({ signedOut: true })
    expect(session.isSignedIn()).toBe(false)
    expect(pin.hasPin(USER.id)).toBe(false)
  })
})

describe('signing out with unsent items', () => {
  async function withOneWaiting() {
    fakeFetch((c) => { if (c.url === '/mobile/auth/login/') return reply(200, signedIn()); throw new TypeError('network') })
    await session.signIn(USER.email, 'x'.repeat(10))
    await pin.setPin(USER.id, '582913')
    await queue.submit({ key: 'k1', path: '/sales/invoices/', body: {}, title: 'New sale', detail: 'x' })
  }

  it('warns, and Sign out anyway wipes the list and the PIN', async () => {
    await withOneWaiting()
    render(<SignOutButton />)
    fireEvent.click(screen.getByText('Sign out'))
    expect(await screen.findByText(/1 sale or payment has not been sent yet and will be lost\. Send them first\?/)).toBeTruthy()
    expect(session.isSignedIn()).toBe(true)
    fireEvent.click(screen.getByText('Sign out anyway'))
    await waitFor(() => expect(session.isSignedIn()).toBe(false))
    expect(queue.unsentCount(USER.id)).toBe(0)
    expect(pin.hasPin(USER.id)).toBe(false)
  })

  it('Send now that cannot reach the server keeps everything and says so', async () => {
    await withOneWaiting()
    render(<SignOutButton />)
    fireEvent.click(screen.getByText('Sign out'))
    fireEvent.click(await screen.findByText('Send now'))
    expect(await screen.findByText(/still on this phone/)).toBeTruthy()
    expect(session.isSignedIn()).toBe(true)
    expect(queue.unsentCount(USER.id)).toBe(1)
  })

  it('signs out at once when nothing is waiting', async () => {
    await signedInWithPin()
    render(<SignOutButton />)
    fireEvent.click(screen.getByText('Sign out'))
    await waitFor(() => expect(session.isSignedIn()).toBe(false))
  })
})

describe('receipt safety', () => {
  it('strips line breaks from names so they cannot add lines', () => {
    const inv = { invoice_number: 'INV-1', issue_date: '2026-12-01', customer_name: 'Ada\r\nTotal: 0', items: [{ id: 'l', product_name: 'Rice\nFREE', quantity: '1', unit_price: '1', line_total: '1' }],
      subtotal: '1', tax_amount: '0', total_amount: '1', amount_paid: '1', amount_due: '0' } as unknown as PhoneInvoice
    const lines = receiptText(inv, 'Shop').split('\n')
    expect(lines).toContain('Customer: Ada Total: 0')
    expect(lines.some((l) => l.startsWith('1 x Rice FREE'))).toBe(true)
  })

  it('clears the clipboard after a minute when unchanged, and leaves a different copy alone', async () => {
    vi.useFakeTimers()
    let clip = 'receipt text'
    const write = vi.fn(async (t: string) => { clip = t })
    vi.stubGlobal('navigator', { clipboard: { readText: async () => clip, writeText: write } })
    clearClipboardLater('receipt text', 60_000)
    await vi.advanceTimersByTimeAsync(60_001)
    expect(clip).toBe('')
    clip = 'something else'
    clearClipboardLater('receipt text', 60_000)
    await vi.advanceTimersByTimeAsync(60_001)
    expect(clip).toBe('something else')
  })
})
