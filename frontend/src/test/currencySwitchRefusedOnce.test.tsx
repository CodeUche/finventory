/**
 * A viewer who tries to switch the currency is refused. The refusal must show once: the page shows it itself,
 * so it asks the global handler to stay quiet.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, cleanup, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import toast from 'react-hot-toast'
import TopBar from '@/components/layout/TopBar'
import { useAuthStore } from '@/store/authStore'

const update = vi.fn()

vi.mock('react-hot-toast', () => ({ default: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))
vi.mock('@/hooks/useModuleAccess', () => ({ useModuleAccess: () => ({ canWrite: true, canEdit: true, canView: true }) }))
vi.mock('@/components/NotificationBell', () => ({ default: () => null }))
vi.mock('@/components/MessagesBell', () => ({ default: () => null }))
vi.mock('@/components/SyncStatusBadge', () => ({ SyncStatusBadge: () => null }))
vi.mock('@/services/api', () => ({
  orgApi: { update: (...a: unknown[]) => update(...a) },
  inventoryApi: {}, salesApi: {}, customerApi: {}, bypassNextGets: () => undefined,
}))

describe('currency switch refusal', () => {
  vi.setConfig({ testTimeout: 30000 })
  beforeEach(() => {
    update.mockReset()
    vi.mocked(toast.error).mockClear()
    useAuthStore.setState({ user: { id: 'u1' }, organisation: { id: 'o1', currency: 'NGN' } } as never)
  })

  it('shows the refusal once, and asks the global handler to stay quiet', async () => {
    update.mockRejectedValue({ response: { status: 403, data: { detail: 'You do not have permission to change this.' } } })
    cleanup()
    render(<MemoryRouter><TopBar onMenuClick={() => undefined} /></MemoryRouter>)
    fireEvent.change(await screen.findByLabelText('Currency', {}, { timeout: 15000 }), { target: { value: 'USD' } })
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1), { timeout: 15000 })
    expect(vi.mocked(toast.error).mock.calls[0][0]).toBe('You do not have permission to change this.')
    expect(update.mock.calls[0][2]).toEqual({ silentErrors: true })
  })
})
