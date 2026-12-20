import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { fakeFetch, reply, signedIn, USER } from './testkit'
import * as session from './session'
import * as pin from './pin'
import * as queue from './queue'
import { planLine } from './plan'
import ForgotPassword from './screens/ForgotPassword'
import { DeleteForm, type DeleteInfo } from './screens/DeleteAccount'
import { SIGN_IN_NOTE } from './screens/SignIn'

beforeEach(() => {
  session.__resetForTests()
  window.localStorage.clear()
  vi.unstubAllGlobals()
  queue.__reloadFromStorage()
})

const type = (label: string | RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })

describe('PIN lock', () => {
  it('stores a salted hash, never the PIN, and accepts only the right PIN', async () => {
    await pin.setPin('u1', '582913')
    const stored = window.localStorage.getItem('audity.phone.pin.v1') ?? ''
    expect(stored).not.toContain('582913')
    expect(JSON.parse(stored)).toMatchObject({ userId: 'u1', rounds: 150000 })
    expect(pin.hasPin('u1')).toBe(true)
    expect(pin.hasPin('someone')).toBe(false)
    expect((await pin.checkPin('u1', '582913')).ok).toBe(true)
    expect(await pin.checkPin('u1', '111222')).toEqual({ ok: false, left: 4 })
  })
  it('refuses easy PINs', () => {
    for (const p of ['123456', '000000', '654321', '12345']) expect(pin.pinProblem(p)).toBeTruthy()
    expect(pin.pinProblem('582913')).toBeNull()
  })
  it('signs out and forgets the PIN after 5 wrong tries', async () => {
    fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, signedIn()) : reply(200, {}))
    await session.signIn(USER.email, 'x'.repeat(10))
    await pin.setPin(USER.id, '582913')
    let last: Awaited<ReturnType<typeof pin.checkPin>> = { ok: false, left: 0 }
    for (let i = 0; i < 5; i += 1) last = await pin.checkPin(USER.id, '999111')
    expect(last).toMatchObject({ ok: false, signedOut: true })
    expect(session.isSignedIn()).toBe(false)
    expect(pin.hasPin(USER.id)).toBe(false)
  })
  it('a correct PIN resets the count', async () => {
    await pin.setPin('u1', '582913')
    for (let i = 0; i < 4; i += 1) await pin.checkPin('u1', '999111')
    expect((await pin.checkPin('u1', '582913')).ok).toBe(true)
    expect(await pin.checkPin('u1', '999111')).toEqual({ ok: false, left: 4 })
  })
})

describe('forgot password', () => {
  it('asks for a code, then sends email, code and the new password twice', async () => {
    const calls = fakeFetch(() => reply(200, { message: 'ok' }))
    const done = vi.fn()
    render(<ForgotPassword startEmail="Ada@Example.com" onDone={done} onCancel={() => undefined} />)
    fireEvent.click(screen.getByText('Send me a code'))
    await screen.findByText('Check your email')
    expect(calls[0]).toMatchObject({ url: '/mobile/auth/password-reset/', body: { email: 'ada@example.com' } })
    type(/6-digit code/, '123456'); type('New password', 'short'); type(/again/, 'short')
    fireEvent.click(screen.getByText('Change password'))
    expect(await screen.findByText(/at least 10 characters/)).toBeTruthy()
    type('New password', 'a-long-password'); type(/again/, 'different-password')
    fireEvent.click(screen.getByText('Change password'))
    expect(await screen.findByText(/not the same/)).toBeTruthy()
    type(/again/, 'a-long-password')
    fireEvent.click(screen.getByText('Change password'))
    await waitFor(() => expect(done).toHaveBeenCalled())
    expect(calls[1]).toMatchObject({ url: '/mobile/auth/password-reset/confirm/',
      body: { email: 'ada@example.com', code: '123456', new_password: 'a-long-password', confirm_password: 'a-long-password' } })
  })
  it('shows the server words for a wrong code', async () => {
    fakeFetch((c) => c.url.endsWith('confirm/') ? reply(400, { error: { code: 'invalid_code', message: 'Invalid or expired reset code.' } }) : reply(200, {}))
    render(<ForgotPassword startEmail="a@b.co" onDone={() => undefined} onCancel={() => undefined} />)
    fireEvent.click(screen.getByText('Send me a code'))
    await screen.findByText('Check your email')
    type(/6-digit code/, '123456'); type('New password', 'a-long-password'); type(/again/, 'a-long-password')
    fireEvent.click(screen.getByText('Change password'))
    expect(await screen.findByText('Invalid or expired reset code.')).toBeTruthy()
  })
})

const INFO: DeleteInfo = { retention_text: 'Records stay.', grace_days: 30, needs_authenticator_code: false, needs_email_code: true, sole_owner_of: [] }

async function signedInUser() {
  const calls = fakeFetch((c) => c.url === '/mobile/auth/login/' ? reply(200, signedIn()) : reply(200, {}))
  await session.signIn(USER.email, 'x'.repeat(10))
  return calls
}

describe('delete my account', () => {
  it('with 2-step off: first call sends a code, second adds the email code, then signs out locally and clears waiting items', async () => {
    const calls = await signedInUser()
    fakeFetch((c) => {
      if (c.url !== '/mobile/account/delete/') return reply(200, {})
      return (c.body as { email_code?: string }).email_code
        ? reply(200, { requested: true, scheduled_for: '2027-01-19T00:00:00Z', grace_days: 30 })
        : reply(202, { code_sent: true, code_minutes: 15 })
    })
    void calls
    const seen = vi.mocked(fetch)
    render(<DeleteForm info={INFO} />)
    type('Your password', 'pw-pw-pw-pw')
    fireEvent.click(screen.getByText('Send me a code'))
    await screen.findByText(/sent a 6-digit code/)
    expect(JSON.parse(String(seen.mock.calls[0][1]?.body))).toEqual({ password: 'pw-pw-pw-pw' })
    type(/code from your email/, '654321')
    fireEvent.click(screen.getByText('Delete my account'))
    await waitFor(() => expect(session.isSignedIn()).toBe(false))
    expect(JSON.parse(String(seen.mock.calls[1][1]?.body))).toEqual({ password: 'pw-pw-pw-pw', email_code: '654321' })
  })

  it('with 2-step on: one call with the authenticator code', async () => {
    await signedInUser()
    fakeFetch(() => reply(200, { requested: true, scheduled_for: 'x', grace_days: 30 }))
    const seen = vi.mocked(fetch)
    render(<DeleteForm info={{ ...INFO, needs_authenticator_code: true, needs_email_code: false }} />)
    type('Your password', 'pw-pw-pw-pw'); type(/authenticator/, '123456')
    fireEvent.click(screen.getByText('Delete my account'))
    await waitFor(() => expect(session.isSignedIn()).toBe(false))
    expect(JSON.parse(String(seen.mock.calls[0][1]?.body))).toEqual({ password: 'pw-pw-pw-pw', mfa_code: '123456' })
  })

  it('a sole owner must confirm, and the confirmation is sent', async () => {
    await signedInUser()
    fakeFetch(() => reply(200, { requested: true, scheduled_for: 'x', grace_days: 30 }))
    const seen = vi.mocked(fetch)
    render(<DeleteForm info={{ ...INFO, needs_authenticator_code: true, needs_email_code: false, sole_owner_of: ['Ada Fabrics'] }} />)
    type('Your password', 'pw-pw-pw-pw'); type(/authenticator/, '123456')
    fireEvent.click(screen.getByText('Delete my account'))
    expect(await screen.findByText(/Tick the box/)).toBeTruthy()
    expect(seen).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByText('Delete my account'))
    await waitFor(() => expect(session.isSignedIn()).toBe(false))
    expect(JSON.parse(String(seen.mock.calls[0][1]?.body))).toMatchObject({ acknowledge_business_kept: true })
  })

  it('handles a 409 sole-owner answer by asking for the tick, and stays signed in on a wrong password', async () => {
    await signedInUser()
    let code = 'sole_owner_confirmation_needed'
    fakeFetch(() => reply(code === 'wrong_password' ? 400 : 409, { error: { code, message: code === 'wrong_password' ? 'x' : 'You are the only owner of: Ada.' } }))
    render(<DeleteForm info={{ ...INFO, needs_authenticator_code: true, needs_email_code: false }} />)
    type('Your password', 'pw-pw-pw-pw'); type(/authenticator/, '123456')
    fireEvent.click(screen.getByText('Delete my account'))
    expect(await screen.findByText(/only owner/)).toBeTruthy()
    expect(screen.getByRole('checkbox')).toBeTruthy()
    code = 'wrong_password'
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByText('Delete my account'))
    expect(await screen.findByText('That password is not right.')).toBeTruthy()
    expect(session.isSignedIn()).toBe(true)
  })
})

describe('plan line and sign-in note', () => {
  it('uses the agreed words and never prices', () => {
    const t = planLine({ plan_name: 'Growth', state: 'active', is_active: true, ends_on: '2027-03-05', message: '' })
    expect(t).toBe('Your plan: Growth, ends on 5 Mar 2027. Manage your plan on the Audity desktop app or contact support.')
    expect(planLine({ plan_name: 'Growth', state: 'expired', is_active: false, ends_on: null, message: '' })).toMatch(/has ended/)
  })
  it('has the exact sign-in note', () => {
    expect(SIGN_IN_NOTE).toBe('Sign in needs internet. Once in, you can keep recording sales and they send when you are back online.')
  })
})
