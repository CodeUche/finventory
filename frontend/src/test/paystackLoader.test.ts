import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { paymentConflictCode } from '@/lib/paystack'

// The loader caches its promise at module level, so load a fresh copy per test.
let loadPaystackScript: () => Promise<void>
beforeEach(async () => {
  vi.resetModules()
  loadPaystackScript = (await import('@/lib/paystack')).loadPaystackScript
})

afterEach(() => {
  document.getElementById('paystack-inline-js')?.remove()
  delete (window as unknown as { PaystackPop?: unknown }).PaystackPop
})

describe('loadPaystackScript', () => {
  it('injects the script once for repeated calls and resolves on load', async () => {
    const a = loadPaystackScript()
    const b = loadPaystackScript()
    expect(a).toBe(b)
    expect(document.querySelectorAll('#paystack-inline-js')).toHaveLength(1)
    // jsdom never downloads the script, so fire the load handler by hand.
    ;(document.getElementById('paystack-inline-js') as HTMLScriptElement).onload?.(new Event('load'))
    await expect(a).resolves.toBeUndefined()
  })

  it('allows a retry after the script fails to load', async () => {
    const first = loadPaystackScript()
    ;(document.getElementById('paystack-inline-js') as HTMLScriptElement).onerror?.(new Event('error'))
    await expect(first).rejects.toThrow()
    const second = loadPaystackScript()
    expect(second).not.toBe(first)
    expect(document.querySelectorAll('#paystack-inline-js')).toHaveLength(1)
  })

  it('resolves immediately when PaystackPop already exists', async () => {
    (window as unknown as { PaystackPop: unknown }).PaystackPop = {}
    await expect(loadPaystackScript()).resolves.toBeUndefined()
  })
})

describe('paymentConflictCode', () => {
  it('reads the two known codes and ignores others', () => {
    expect(paymentConflictCode({ response: { data: { code: 'payment_in_progress' } } })).toBe('payment_in_progress')
    expect(paymentConflictCode({ response: { data: { code: 'payment_already_completed' } } })).toBe('payment_already_completed')
    expect(paymentConflictCode({ response: { data: { code: 'x' } } })).toBeNull()
    expect(paymentConflictCode(new Error('x'))).toBeNull()
  })
})
