import { describe, it, expect } from 'vitest'
import { voidBlockedHint, refundDoneText, REFUND_PENDING_AT_PROVIDER } from '@/lib/refundReasons'
import { apiErrorMessage } from '@/lib/utils'

describe('voidBlockedHint', () => {
  it('blocks a paid, delivered invoice and points to the return', () => {
    expect(voidBlockedHint({ status: 'paid' })).toMatch(/Process Return/)
    expect(voidBlockedHint({ status: 'paid', is_deferred: true, fulfilled_at: '2026-12-01T10:00:00Z' })).toMatch(/Process Return/)
  })
  it('blocks a returned invoice with a clear reason', () => {
    expect(voidBlockedHint({ status: 'returned' })).toMatch(/already been returned/)
  })
  it('allows paid but not yet delivered (fulfil later), and unpaid invoices', () => {
    expect(voidBlockedHint({ status: 'paid', is_deferred: true, fulfilled_at: null })).toBeNull()
    expect(voidBlockedHint({ status: 'credit' })).toBeNull()
    expect(voidBlockedHint({ status: 'confirmed' })).toBeNull()
    expect(voidBlockedHint(null)).toBeNull()
  })
})

describe('refundDoneText', () => {
  it('says pending at provider while any line waits for the provider', () => {
    expect(refundDoneText([{ status: 'pending' }])).toBe(REFUND_PENDING_AT_PROVIDER)
    expect(refundDoneText([{ status: 'paid' }, { status: 'pending' }])).toBe(REFUND_PENDING_AT_PROVIDER)
  })
  it('says done only when nothing is pending', () => {
    expect(refundDoneText([{ status: 'paid' }])).toBe('Refund done')
    expect(refundDoneText(undefined)).toBe('Refund done')
    expect(refundDoneText([], 'Approved and carried out')).toBe('Approved and carried out')
  })
})

describe('apiErrorMessage shows the server words', () => {
  const resp = (data: unknown) => ({ response: { status: 422, data } })
  it('reads error as a string, error.message, or detail', () => {
    expect(apiErrorMessage(resp({ error: 'Paid invoices cannot be voided without a return process.' }), 'x')).toMatch(/cannot be voided/)
    expect(apiErrorMessage(resp({ error: { message: 'Nope' } }), 'x')).toBe('Nope')
    expect(apiErrorMessage(resp({ detail: 'You do not have permission.' }), 'x')).toBe('You do not have permission.')
  })
  it('falls back only when the server said nothing', () => {
    expect(apiErrorMessage(resp({}), 'Failed to void invoice')).toBe('Failed to void invoice')
  })
})
