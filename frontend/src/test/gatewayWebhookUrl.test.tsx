import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import GatewayWebhookUrl from '@/components/GatewayWebhookUrl'

vi.mock('react-hot-toast', () => ({ default: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))

describe('Settings > Payments webhook address', () => {
  it('shows and copies the business address', () => {
    const writeText = vi.fn(() => Promise.resolve())
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const url = 'https://api.example.com/api/v1/payments/webhook/paystack/abc/'
    render(<GatewayWebhookUrl url={url} />)
    expect((screen.getByLabelText('Your webhook address') as HTMLInputElement).value).toBe(url)
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(writeText).toHaveBeenCalledWith(url)
  })
})
