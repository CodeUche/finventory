/** Casualty write-offs that need a second person: the waiting state, the list, approve and reject. */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'

const inventoryApi = vi.hoisted(() => ({
  writeoffRequests: vi.fn(), approveWriteoff: vi.fn(), rejectWriteoff: vi.fn(), writeoffRequestAttachment: vi.fn(),
}))
vi.mock('@/services/api', () => ({ inventoryApi, hasMutationInFlight: () => false, hasMutationInFlightNow: () => false }))
const dialogs = vi.hoisted(() => ({ confirmDialog: vi.fn(), promptDialog: vi.fn(), alertDialog: vi.fn() }))
vi.mock('@/lib/dialog', () => dialogs)
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock('react-hot-toast', () => ({ default: toast }))

import WriteOffRequests, { isWriteoffPending, WRITEOFF_WAITING_TEXT } from '@/components/inventory/WriteOffRequests'

const row = (over = {}) => ({
  id: 'w1', status: 'pending', product_name: 'Rice 50kg', warehouse_name: 'Main', quantity: '-3.00',
  reason: 'Fire at the back store', reason_code: 'fire', requested_by_email: 'mgr@shop.com', has_attachment: true,
  created_at: '2026-12-05T10:00:00Z', ...over,
})

beforeEach(() => {
  Object.values(inventoryApi).forEach((f) => f.mockReset())
  Object.values(toast).forEach((f) => f.mockReset())
  dialogs.confirmDialog.mockResolvedValue(true)
  dialogs.promptDialog.mockResolvedValue('Not enough proof')
  inventoryApi.writeoffRequests.mockResolvedValue({ data: { results: [row()] } })
})
afterEach(() => cleanup())

describe('isWriteoffPending', () => {
  it('is true for the 202 answer, false for a finished write-off', () => {
    expect(isWriteoffPending({ status: 202, data: { status: 'pending' } })).toBe(true)
    expect(isWriteoffPending({ status: 200, data: {} })).toBe(false)
    expect(isWriteoffPending(undefined)).toBe(false)
  })
})

describe('WriteOffRequests', () => {
  it('shows the waiting state and the request to an owner, who can approve it', async () => {
    inventoryApi.approveWriteoff.mockResolvedValue({ data: {} })
    const onChanged = vi.fn()
    render(<WriteOffRequests canDecide userEmail="owner@shop.com" onChanged={onChanged} />)
    expect(await screen.findByText(WRITEOFF_WAITING_TEXT)).toBeTruthy()
    expect(screen.getByText(/Rice 50kg/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(inventoryApi.approveWriteoff).toHaveBeenCalledWith('w1'))
    expect(dialogs.confirmDialog).toHaveBeenCalled()          // an in-app dialog, never a native box
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
  })

  it('the person who asked cannot approve their own, and is told why', async () => {
    render(<WriteOffRequests canDecide userEmail="MGR@shop.com" />)
    await screen.findByText(WRITEOFF_WAITING_TEXT)
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(screen.getByText(/someone else has to approve/)).toBeTruthy()
  })

  it('reject sends the note; a refusal from the server is shown in its own words', async () => {
    inventoryApi.rejectWriteoff.mockRejectedValue({ response: { status: 422, data: { error: 'This write-off has already been dealt with.' } } })
    render(<WriteOffRequests canDecide userEmail="owner@shop.com" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Reject' }))
    await waitFor(() => expect(inventoryApi.rejectWriteoff).toHaveBeenCalledWith('w1', 'Not enough proof'))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('This write-off has already been dealt with.'))
  })

  it('a manager sees the waiting list but no approve or reject buttons', async () => {
    render(<WriteOffRequests canDecide={false} userEmail="mgr@shop.com" />)
    await screen.findByText(WRITEOFF_WAITING_TEXT)
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Reject' })).toBeNull()
  })

  it('shows nothing when no request is waiting', async () => {
    inventoryApi.writeoffRequests.mockResolvedValue({ data: { results: [] } })
    render(<WriteOffRequests canDecide userEmail="owner@shop.com" />)
    await waitFor(() => expect(inventoryApi.writeoffRequests).toHaveBeenCalled())
    expect(screen.queryByTestId('writeoff-requests')).toBeNull()
  })
})
