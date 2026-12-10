import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, cleanup, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import AcceptInvitePage from '@/pages/auth/AcceptInvitePage'
import { useAuthStore } from '@/store/authStore'

vi.mock('@/services/api', () => ({
  orgApi: {
    previewInvitation: vi.fn(() => Promise.resolve({ data: {
      token: 't', email: 'Right@Example.com', role: 'staff', org_name: 'Acme', status: 'pending',
      invited_by_name: 'Boss', expires_at: '2027-01-01',
    } })),
    acceptInvitation: vi.fn(),
    rejectInvitation: vi.fn(),
  },
}))

const open = async (email: string) => {
  cleanup()
  useAuthStore.setState({ isAuthenticated: true, user: { id: 'u1', email } } as never)
  render(
    <MemoryRouter initialEntries={['/accept-invite/t']}>
      <Routes><Route path="/accept-invite/:token" element={<AcceptInvitePage mode="accept" />} /></Routes>
    </MemoryRouter>,
  )
  await waitFor(() => expect(screen.getByText('Acme')).toBeTruthy())
}

describe('Accept invitation: the signed-in email must match', () => {
  beforeEach(() => cleanup())

  it('another account sees why and cannot accept', async () => {
    await open('other@example.com')
    expect(screen.getByRole('alert').textContent).toContain('other@example.com')
    expect(screen.queryByRole('button', { name: /accept/i })).toBeNull()
  })

  it('the invited email, in any letter case, can accept', async () => {
    await open('right@example.com')
    expect(screen.getByRole('button', { name: /accept/i })).toBeTruthy()
  })
})
