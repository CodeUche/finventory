import { describe, it, expect } from 'vitest'
import { clientCountLabel, anySalesShown } from '@/lib/partnerDashboard'

describe('partner dashboard wording', () => {
  it('never says undefined when there are no clients', () => {
    expect(clientCountLabel({})).toBe('across 0 clients')
    expect(clientCountLabel(undefined)).toBe('across 0 clients')
  })
  it('uses the right singular and plural', () => {
    expect(clientCountLabel({ client_count: 1 })).toBe('across 1 client')
    expect(clientCountLabel({ client_count: 3 })).toBe('across 3 clients')
  })
  it('falls back to the list length when the total is missing', () => {
    expect(clientCountLabel({}, 2)).toBe('across 2 clients')
  })
  it('hides sales only when every client hides it', () => {
    expect(anySalesShown([])).toBe(true)
    expect(anySalesShown([{ sales_hidden: true }])).toBe(false)
    expect(anySalesShown([{ sales_hidden: true }, { sales_hidden: false }])).toBe(true)
  })
})
