import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { PartnerChannelSection, partnerAnnualAvailable, partnerPlanFor } from '@/pages/BillingPage'

const plan = (slug: string, interval: 'monthly' | 'annual', price: string) =>
  ({ id: `id-${slug}`, slug, name: slug, interval, price, trial_days: 0, features: {} }) as never

const monthly = [
  plan('partner-starter', 'monthly', '30000.00'),
  plan('partner-pro', 'monthly', '75000.00'),
  plan('partner-agency', 'monthly', '150000.00'),
]
const annual = [
  plan('partner-starter-annual', 'annual', '360000.00'),
  plan('partner-pro-annual', 'annual', '900000.00'),
  plan('partner-agency-annual', 'annual', '1800000.00'),
]

const section = (plans: never[], onSubscribe = vi.fn(), currentPlanSlug?: string) => {
  render(
    <PartnerChannelSection
      plans={plans}
      currentPlanSlug={currentPlanSlug}
      onSubscribe={onSubscribe}
      onStartTrial={() => {}}
      subscribing={null}
      trialUsed
    />,
  )
  return onSubscribe
}

afterEach(cleanup)

describe('partner Monthly/Annual toggle', () => {
  it('picks the matching plan for each tier and interval', () => {
    const all = [...monthly, ...annual] as never[]
    expect(partnerPlanFor(all, 'partner-pro', 'monthly')).toBe(monthly[1])
    expect(partnerPlanFor(all, 'partner-pro', 'annual')).toBe(annual[1])
    expect(partnerAnnualAvailable(all)).toBe(true)
  })

  it('shows the real yearly price and claims no saving', () => {
    section([...monthly, ...annual] as never[])
    fireEvent.click(screen.getByRole('button', { name: 'Annual' }))
    expect(screen.getByText('₦360,000')).toBeTruthy()
    expect(screen.getByText('₦900,000')).toBeTruthy()
    expect(screen.getByText('₦1,800,000')).toBeTruthy()
    expect(screen.queryByText(/save/i)).toBeNull()
    expect(screen.queryByText(/free/i, { selector: 'span.text-green-400' })).toBeNull()
  })

  it('subscribes to the annual plan on Annual and the monthly plan after switching back', () => {
    const onSubscribe = section([...monthly, ...annual] as never[])
    fireEvent.click(screen.getByRole('button', { name: 'Annual' }))
    fireEvent.click(screen.getByRole('button', { name: /Subscribe.*₦900,000\/yr/ }))
    expect(onSubscribe).toHaveBeenLastCalledWith(annual[1])
    fireEvent.click(screen.getByRole('button', { name: 'Monthly' }))
    fireEvent.click(screen.getByRole('button', { name: /Subscribe.*₦75,000\/mo/ }))
    expect(onSubscribe).toHaveBeenLastCalledWith(monthly[1])
  })

  it('never buys the monthly plan while Annual is selected, even if one annual plan is missing', () => {
    const onSubscribe = section([...monthly, annual[0], annual[2]] as never[])
    fireEvent.click(screen.getByRole('button', { name: 'Annual' }))
    const missing = screen.getByRole('button', { name: /Not available yet/ })
    expect((missing as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(missing)
    expect(onSubscribe).not.toHaveBeenCalled()
  })

  it('is hidden, and monthly only, when no partner annual plan exists', () => {
    section(monthly as never[])
    expect(screen.queryByRole('button', { name: 'Annual' })).toBeNull()
    expect(screen.queryByText('Billing interval:')).toBeNull()
    expect(screen.getByText('₦75,000')).toBeTruthy()
  })

  it('marks the annual plan as current only on the Annual view', () => {
    section([...monthly, ...annual] as never[], vi.fn(), 'partner-pro-annual')
    expect(screen.queryByText('Current')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Annual' }))
    expect(screen.getByText('Current')).toBeTruthy()
  })
})
