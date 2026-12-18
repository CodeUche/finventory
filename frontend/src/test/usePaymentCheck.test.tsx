import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { usePaymentCheck } from '@/hooks/usePaymentCheck'

const checkPayment = vi.fn()
vi.mock('@/services/api', () => ({ subscriptionApi: { checkPayment: (ref: string) => checkPayment(ref) } }))

beforeEach(() => { vi.useFakeTimers(); checkPayment.mockReset() })
afterEach(() => { vi.useRealTimers() })

describe('Billing payment check', () => {
  it('asks the server about the payment and reports it as confirmed', async () => {
    checkPayment.mockResolvedValue({ data: { status: 'success' } })
    const onConfirmed = vi.fn()
    const { result } = renderHook(() => usePaymentCheck(onConfirmed))
    let r = ''
    await act(async () => { r = await result.current.checkNow('SUB-1') })
    expect(checkPayment).toHaveBeenCalledWith('SUB-1')
    expect(r).toBe('confirmed')
    expect(onConfirmed).toHaveBeenCalledTimes(1)
  })

  it('says pending, without confirming, while Paystack has not confirmed', async () => {
    checkPayment.mockResolvedValue({ data: { status: 'pending' } })
    const onConfirmed = vi.fn()
    const { result } = renderHook(() => usePaymentCheck(onConfirmed))
    let r = ''
    await act(async () => { r = await result.current.checkNow('SUB-1') })
    expect(r).toBe('pending')
    expect(onConfirmed).not.toHaveBeenCalled()
  })

  it('has nothing to check when no payment was opened', async () => {
    const { result } = renderHook(() => usePaymentCheck(vi.fn()))
    let r = ''
    await act(async () => { r = await result.current.checkNow() })
    expect(r).toBe('none')
    expect(checkPayment).not.toHaveBeenCalled()
  })

  it('keeps checking after the checkout opens and stops once confirmed', async () => {
    checkPayment
      .mockResolvedValueOnce({ data: { status: 'pending' } })
      .mockResolvedValueOnce({ data: { status: 'pending' } })
      .mockResolvedValue({ data: { status: 'success' } })
    const onConfirmed = vi.fn()
    const { result } = renderHook(() => usePaymentCheck(onConfirmed))
    act(() => { result.current.watch('SUB-9') })
    for (let i = 0; i < 3; i++) await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
    expect(checkPayment).toHaveBeenCalledTimes(3)
    expect(onConfirmed).toHaveBeenCalledTimes(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(9000) })
    expect(checkPayment).toHaveBeenCalledTimes(3) // stopped
    // Refresh status with no argument re-uses the remembered reference.
    checkPayment.mockResolvedValue({ data: { status: 'pending' } })
    await act(async () => { await result.current.checkNow() })
    expect(checkPayment).toHaveBeenLastCalledWith('SUB-9')
  })

  it('a network error is not reported as paid or as pending', async () => {
    checkPayment.mockRejectedValue(new Error('offline'))
    const { result } = renderHook(() => usePaymentCheck(vi.fn()))
    let r = ''
    await act(async () => { r = await result.current.checkNow('SUB-1') })
    expect(r).toBe('error')
  })
})
