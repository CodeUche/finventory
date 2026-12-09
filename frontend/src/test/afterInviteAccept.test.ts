import { describe, it, expect, vi, beforeEach } from 'vitest'
import { refreshAfterInviteAccept } from '@/lib/afterInviteAccept'
import { useAuthStore } from '@/store/authStore'

const list = vi.fn()
vi.mock('@/services/api', () => ({ orgApi: { list: (...a: unknown[]) => list(...a) } }))

describe('refreshAfterInviteAccept', () => {
  beforeEach(() => {
    list.mockReset()
    useAuthStore.setState({ organisation: null, organisations: [] } as never)
  })

  it('a new user with no business gets the joined one opened', async () => {
    list.mockResolvedValue({ data: { results: [{ id: 'a', name: 'Other' }, { id: 'b', name: 'Joined Ltd' }] } })
    await refreshAfterInviteAccept({ organisation: 'b', org_name: 'Joined Ltd' })
    expect(useAuthStore.getState().organisations.map((o) => o.id)).toEqual(['a', 'b'])
    expect(useAuthStore.getState().organisation?.id).toBe('b')
  })

  it('finds the business by name when the id is not sent', async () => {
    list.mockResolvedValue({ data: [{ id: 'a', name: 'Other' }, { id: 'b', name: 'Joined Ltd' }] })
    await refreshAfterInviteAccept({ org_name: 'Joined Ltd' })
    expect(useAuthStore.getState().organisation?.id).toBe('b')
  })

  it('keeps the business the person is already working in', async () => {
    useAuthStore.setState({ organisation: { id: 'a', name: 'Mine' }, organisations: [{ id: 'a' }] } as never)
    list.mockResolvedValue({ data: { results: [{ id: 'a', name: 'Mine' }, { id: 'b', name: 'Joined Ltd' }] } })
    await refreshAfterInviteAccept({ organisation: 'b' })
    expect(useAuthStore.getState().organisation?.id).toBe('a')
    expect(useAuthStore.getState().organisations).toHaveLength(2)
  })

  it('changes nothing when the list comes back empty', async () => {
    list.mockResolvedValue({ data: { results: [] } })
    await refreshAfterInviteAccept({ organisation: 'b' })
    expect(useAuthStore.getState().organisation).toBeNull()
  })
})
