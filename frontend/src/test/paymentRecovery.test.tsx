import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import SubscriptionPaywall from '@/components/SubscriptionPaywall'
import IntegrationsPage from '@/pages/settings/IntegrationsPage'

vi.mock('@/services/api', () => ({
  subscriptionApi: {
    initiatePayment: vi.fn(async () => ({
      data: { access_code: 'a', reference: 'SUB-1', public_key: 'pk', amount_kobo: 100, email: 'e@x.co', authorization_url: 'u' },
    })),
    checkPayment: vi.fn(async () => ({ data: { status: 'pending' } })),
  },
  bypassNextGets: vi.fn(),
}))

vi.mock('@/services/integrationsApi', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  integrationsApi: {
    products: vi.fn(async () => ({
      data: [{ id: '1', key: 'zapier', name: 'Zapier', description: '', price: '5000.00', entitlement_status: 'pending' }],
    })),
    listWebhooks: vi.fn(async () => ({ data: [] })),
    listApiKeys: vi.fn(async () => ({ data: [] })),
    restorePurchase: vi.fn(async () => { throw new Error('not paid') }),
  },
}))

afterEach(() => {
  cleanup()
  delete (window as unknown as { PaystackPop?: unknown }).PaystackPop
})

describe('after closing the Paystack popup', () => {
  it('shows the paywall Renew button again right away', async () => {
    let close: () => void = () => {}
    (window as unknown as { PaystackPop: unknown }).PaystackPop = {
      setup: (opts: { onClose: () => void }) => { close = opts.onClose; return { openIframe: () => {} } },
    }
    const open = vi.fn()
    render(<SubscriptionPaywall
      subscription={{ is_expired: true, plan: { id: 'p', name: 'Business' } } as never}
      onDismiss={open} onGoToBilling={() => {}} />)
    fireEvent.click(screen.getByRole('button', { name: 'Renew Business Plan' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Renew Business Plan' })).toBeEnabled())
    close()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Renew Business Plan' })).toBeEnabled())
    expect(screen.queryByText(/Waiting for payment confirmation/)).toBeNull()
  })
})

describe('integration with an unfinished payment', () => {
  it('offers Purchase next to Restore access', async () => {
    render(<IntegrationsPage />)
    expect(await screen.findByRole('button', { name: /Restore access/ })).toBeTruthy()
    expect(screen.getByRole('button', { name: /^Purchase/ })).toBeTruthy()
  })
})
