/** Helpers shared by the phone tests: a fake server answer and a fake fetch. */
import { vi } from 'vitest'

export interface Call { url: string; method: string; headers: Record<string, string>; body: unknown }

export const reply = (status: number, body: unknown = {}): Response =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

export const BIZ = { id: '11111111-1111-4111-8111-111111111111', name: 'Ada Fabrics', currency: 'NGN', role: 'owner', mobile_level: 'full', blocked: null }
export const USER = { id: 'u1', email: 'ada@example.com', first_name: 'Ada', last_name: 'O' }
export const signedIn = (businesses: unknown[] = [BIZ], access = 'A1', refresh = 'R1') => ({
  session_id: 's1', tokens: { access, refresh }, user: USER, businesses,
})

/** Install a fake fetch. `handler` sees every call and returns the answer. */
export function fakeFetch(handler: (c: Call) => Response | Promise<Response>) {
  const calls: Call[] = []
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const call: Call = {
      url: String(url).replace(/^.*\/api\/v1/, ''),
      method: init?.method ?? 'GET',
      headers: { ...(init?.headers as Record<string, string> | undefined) },
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
    }
    calls.push(call)
    return handler(call)
  })
  vi.stubGlobal('fetch', fn)
  return calls
}
