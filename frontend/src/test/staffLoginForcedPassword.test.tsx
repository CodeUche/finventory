import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import SubAccountLoginPage from '@/pages/auth/SubAccountLoginPage'

const staffLogin = vi.fn()
const mfaVerify = vi.fn()
const changePassword = vi.fn()

vi.mock('@/services/api', () => ({
  api: { defaults: { headers: { common: {} } } },
  authApi: {
    staffLogin: (...a: unknown[]) => staffLogin(...a),
    mfaVerify: (...a: unknown[]) => mfaVerify(...a),
    changePassword: (...a: unknown[]) => changePassword(...a),
  },
  bypassNextGets: vi.fn(),
}))
vi.mock('@/lib/analytics', () => ({ identifyUser: vi.fn() }))
vi.mock('@/components/auth/AuthShell', () => ({ default: ({ children }: { children: React.ReactNode }) => <div>{children}</div> }))

afterEach(() => { cleanup(); staffLogin.mockReset(); mfaVerify.mockReset(); changePassword.mockReset() })

const signedIn = { user: { id: 'u', email: 's@x.co', must_change_password: true }, organisations: [{ id: 'o', name: 'Org' }] }

async function reachCodeStep() {
  render(<MemoryRouter><SubAccountLoginPage /></MemoryRouter>)
  fireEvent.change(screen.getByPlaceholderText('e.g. john'), { target: { value: 'sam' } })
  fireEvent.change(screen.getByPlaceholderText('e.g. acme-corp'), { target: { value: 'acme' } })
  const pw = document.querySelector('input[type="password"]') as HTMLInputElement
  fireEvent.change(pw, { target: { value: 'oldpassword1' } })
  fireEvent.click(screen.getByRole('button', { name: /Sign in to workspace/ }))
  await screen.findByText('Two-factor authentication')
}

describe('staff sign in with 2-step and a forced password change', () => {
  it('shows the set-password box on top of the code step after the code is accepted', async () => {
    staffLogin.mockResolvedValue({ data: { mfa_required: true, mfa_token: 'tok' } })
    mfaVerify.mockResolvedValue({ data: { tokens: { access: 'h.p.s', refresh: 'r.t' }, user: signedIn.user, organisations: signedIn.organisations } })
    await reachCodeStep()
    fireEvent.change(screen.getByPlaceholderText('000000'), { target: { value: '123456' } })
    fireEvent.click(screen.getByRole('button', { name: /Verify/ }))
    expect(await screen.findByText('Set your password')).toBeTruthy()
  })

  it('asks for a new code if signing in again after the password change needs one', async () => {
    staffLogin
      .mockResolvedValueOnce({ data: { mfa_required: true, mfa_token: 'tok' } })
      .mockResolvedValueOnce({ data: { mfa_required: true, mfa_token: 'tok2' } })
    mfaVerify.mockResolvedValue({ data: { tokens: { access: 'h.p.s', refresh: 'r.t' }, user: signedIn.user, organisations: signedIn.organisations } })
    changePassword.mockResolvedValue({ data: {} })
    await reachCodeStep()
    fireEvent.change(screen.getByPlaceholderText('000000'), { target: { value: '123456' } })
    fireEvent.click(screen.getByRole('button', { name: /Verify/ }))
    await screen.findByText('Set your password')
    fireEvent.change(screen.getByPlaceholderText('At least 10 characters'), { target: { value: 'brandnewpass1' } })
    fireEvent.change(screen.getByPlaceholderText('Repeat new password'), { target: { value: 'brandnewpass1' } })
    fireEvent.click(screen.getByRole('button', { name: /Set password/ }))
    await waitFor(() => expect(changePassword).toHaveBeenCalled())
    await waitFor(() => expect(screen.queryByText('Set your password')).toBeNull())
    expect(screen.getByText('Two-factor authentication')).toBeTruthy()
  })
})
