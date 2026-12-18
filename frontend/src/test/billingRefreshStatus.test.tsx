import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import BillingPage from '@/pages/BillingPage'

const checkPayment = vi.fn(async (_ref: string) => ({ data: { status: 'pending' } }))

vi.mock('@/services/api', () => ({
  subscriptionApi: {
    plans: vi.fn(async () => ({ data: [] })),
    current: vi.fn(async () => ({ data: { id: 's1', plan: { id: 'p', slug: 'free', name: 'Free', price: '0.00' }, status: 'active' } })),
    payments: vi.fn(async () => ({ data: [{ id: 'x', amount: '35000.00', currency: 'NGN', status: 'pending', description: 'Business', created_at: '2026-12-18', reference: 'SUB-7' }] })),
    checkPayment: (ref: string) => checkPayment(ref),
  },
  orgApi: { list: vi.fn(async () => ({ data: [] })) },
  partnerApi: { commission: vi.fn(async () => ({ data: {} })) },
  authApi: { profile: vi.fn(async () => ({ data: {} })) },
  bypassNextGets: vi.fn(),
}))

afterEach(() => { cleanup(); checkPayment.mockClear() })

describe('Billing "Paid but plan not activated? Refresh status"', () => {
  it('asks the server about the unfinished payment instead of only reloading the plan', async () => {
    render(<MemoryRouter><BillingPage /></MemoryRouter>)
    const button = await screen.findByRole('button', { name: /Refresh status/ })
    // wait until the payment list has loaded
    await waitFor(() => expect(button).toBeEnabled())
    await new Promise((r) => setTimeout(r, 50))
    fireEvent.click(button)
    await waitFor(() => expect(checkPayment).toHaveBeenCalledWith('SUB-7'))
  })
})
