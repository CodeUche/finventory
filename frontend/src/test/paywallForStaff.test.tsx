import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import SubscriptionPaywall from '@/components/SubscriptionPaywall'

vi.mock('@/services/api', () => ({ subscriptionApi: {}, bypassNextGets: vi.fn() }))

describe('expired plan, member without billing access', () => {
  it('says who can renew and offers no payment button', () => {
    render(<SubscriptionPaywall
      subscription={{ restricted: true, is_expired: true, plan: { name: 'Business' } } as never}
      onDismiss={() => {}} onGoToBilling={() => {}} />)
    expect(screen.getByRole('alertdialog').textContent).toContain('Ask the owner or an admin to renew it')
    expect(screen.queryByRole('button', { name: /renew|different plan/i })).toBeNull()
    expect(screen.getByRole('button', { name: 'Sign out' })).toBeTruthy()
  })
})
