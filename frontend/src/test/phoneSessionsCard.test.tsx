import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

const list = vi.fn()
const revoke = vi.fn()
const revokeAll = vi.fn()
vi.mock('@/services/api', () => ({
  mobileSessionsApi: { list: (...a: unknown[]) => list(...a), revoke: (...a: unknown[]) => revoke(...a), revokeAll: (...a: unknown[]) => revokeAll(...a) },
}))
const confirm = vi.fn()
vi.mock('@/lib/dialog', () => ({ confirmDialog: (...a: unknown[]) => confirm(...a) }))
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }))

import PhoneSessionsCard from '@/components/settings/PhoneSessionsCard'
import type { MobileAccessMember } from '@/types'

const members: MobileAccessMember[] = [
  { membership_id: 'm1', user_id: 'u1', name: 'Tunde Bakare', email: 't@x.com', role: 'manager', mobile_level: 'full', can_use_phone: true },
  { membership_id: 'm2', user_id: 'u2', name: 'Staff One', email: 's@x.com', role: 'employee', mobile_level: 'off', can_use_phone: false },
]
const sess = (id: string, name: string) => ({ id, device_name: name, platform: 'android' as const, app_version: '1.0', signed_in_at: '2026-12-01T00:00:00Z', last_used_at: null })

beforeEach(() => {
  vi.clearAllMocks()
  list.mockResolvedValue({ data: { results: [sess('a', 'Tecno One'), sess('b', 'Samsung Two')] } })
  revoke.mockResolvedValue({ data: { signed_out: true } })
  revokeAll.mockResolvedValue({ data: { signed_out: 2 } })
  confirm.mockResolvedValue(true)
})

describe('PhoneSessionsCard', () => {
  it('only offers people who can use a phone, and lists their phones', async () => {
    render(<PhoneSessionsCard members={members} />)
    expect(screen.queryByText('Staff One')).toBeNull()
    await userEvent.selectOptions(screen.getByLabelText('Person'), 'm1')
    expect(await screen.findByText('Tecno One')).toBeTruthy()
    expect(list).toHaveBeenCalledWith('m1')
    expect(screen.getAllByText(/Not used yet/).length).toBe(2)
  })

  it('signs one phone out after a confirm', async () => {
    render(<PhoneSessionsCard members={members} />)
    await userEvent.selectOptions(screen.getByLabelText('Person'), 'm1')
    await screen.findByText('Tecno One')
    await userEvent.click(screen.getAllByRole('button', { name: /^Sign out$/ })[0])
    await waitFor(() => expect(revoke).toHaveBeenCalledWith('m1', 'a'))
    await waitFor(() => expect(screen.queryByText('Tecno One')).toBeNull())
    expect(screen.getByText('Samsung Two')).toBeTruthy()
  })

  it('does nothing when the confirm is cancelled', async () => {
    confirm.mockResolvedValue(false)
    render(<PhoneSessionsCard members={members} />)
    await userEvent.selectOptions(screen.getByLabelText('Person'), 'm1')
    await screen.findByText('Tecno One')
    await userEvent.click(screen.getByRole('button', { name: /Sign out of all phones/ }))
    expect(revokeAll).not.toHaveBeenCalled()
  })

  it('signs out all phones', async () => {
    render(<PhoneSessionsCard members={members} />)
    await userEvent.selectOptions(screen.getByLabelText('Person'), 'm1')
    await screen.findByText('Tecno One')
    await userEvent.click(screen.getByRole('button', { name: /Sign out of all phones/ }))
    await waitFor(() => expect(revokeAll).toHaveBeenCalledWith('m1'))
    expect(await screen.findByText(/not signed in on any phone/)).toBeTruthy()
  })

  it('shows a plain message and a retry when the list cannot load', async () => {
    list.mockRejectedValueOnce({ response: { status: 500, data: {} } })
    render(<PhoneSessionsCard members={members} />)
    await userEvent.selectOptions(screen.getByLabelText('Person'), 'm1')
    expect(await screen.findByRole('alert')).toBeTruthy()
    expect(screen.getByText(/problem on the server/)).toBeTruthy()
    await userEvent.click(screen.getByRole('button', { name: /Try again/ }))
    expect(await screen.findByText('Tecno One')).toBeTruthy()
  })
})
