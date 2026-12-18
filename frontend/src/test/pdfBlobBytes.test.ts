import { describe, expect, it, vi } from 'vitest'
import { blobToBase64 } from '@/lib/invoicePdf'

describe('PDF bytes come straight from the Blob', () => {
  it('turns a Blob into base64 without fetching any address', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    const bytes = new Uint8Array([37, 80, 68, 70, 45, 49, 46, 52, 0, 255]) // "%PDF-1.4" then 0 and 255
    expect(await blobToBase64(new Blob([bytes], { type: 'application/pdf' }))).toBe(btoa(String.fromCharCode(...bytes)))
    expect(fetchSpy).not.toHaveBeenCalled()
    fetchSpy.mockRestore()
  })

  it('handles a PDF bigger than one chunk', async () => {
    const big = new Uint8Array(100_000).map((_, i) => i % 251)
    const text = atob(await blobToBase64(new Blob([big])))
    expect(text.length).toBe(100_000)
    expect(text.charCodeAt(99_999)).toBe(99_999 % 251)
  })
})
