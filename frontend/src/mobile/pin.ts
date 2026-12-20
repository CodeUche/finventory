/**
 * The 6-digit PIN that unlocks the app after it locked itself (5 minutes without a touch, or a minute
 * away from the app).
 *
 * The PIN is never stored. What is kept on the phone is a random salt and a slow hash (PBKDF2 with
 * SHA-256, 150,000 rounds). 5 wrong tries in a row sign the phone out and forget the PIN. A PIN belongs
 * to one person: another person signing in on this phone has to make their own.
 */
import { useSyncExternalStore } from 'react'
import { Capacitor } from '@capacitor/core'
import { readJson, removeText, writeJson } from './storage'
import { registerWipe, signOutBecause } from './session'

const KEY = 'audity.phone.pin.v1'
const ROUNDS = 150_000
export const MAX_TRIES = 5
export const PIN_PATTERN = /^\d{6}$/

interface PinRecord { v: 1; userId: string; salt: string; hash: string; rounds: number }

let wrong = 0
/** When the PIN was last typed correctly. Money actions ask again after 60 seconds. */
let lastEntry = 0
export const REENTER_MS = 60_000
export const pinEnteredRecently = (): boolean => Date.now() - lastEntry <= REENTER_MS
let version = 0
const listeners = new Set<() => void>()
const bump = () => { version += 1; listeners.forEach((fn) => fn()) }

const toHex = (b: ArrayBuffer | Uint8Array) => Array.from(new Uint8Array(b as ArrayBuffer), (x) => x.toString(16).padStart(2, '0')).join('')
const fromHex = (h: string) => new Uint8Array((h.match(/../g) ?? []).map((x) => parseInt(x, 16)))

async function derive(pin: string, salt: Uint8Array, rounds: number): Promise<string> {
  const subtle = globalThis.crypto.subtle
  const key = await subtle.importKey('raw', new TextEncoder().encode(pin), 'PBKDF2', false, ['deriveBits'])
  return toHex(await subtle.deriveBits({ name: 'PBKDF2', hash: 'SHA-256', salt: salt as BufferSource, iterations: rounds }, key, 256))
}

function record(): PinRecord | null {
  const r = readJson<PinRecord | null>(KEY, null)
  return r && r.v === 1 && typeof r.hash === 'string' && typeof r.salt === 'string' ? r : null
}

/** Is there a PIN for this person on this phone? */
export const hasPin = (userId: string): boolean => record()?.userId === userId

export function usePinVersion(): number {
  return useSyncExternalStore((fn) => { listeners.add(fn); return () => { listeners.delete(fn) } }, () => version)
}

/** null when the PIN is allowed, otherwise the words to show. */
export function pinProblem(pin: string): string | null {
  if (!PIN_PATTERN.test(pin)) return 'The PIN must be exactly 6 digits.'
  if (/^(\d)\1{5}$/.test(pin) || '0123456789'.includes(pin) || '9876543210'.includes(pin)) {
    return 'That PIN is too easy to guess. Pick another one.'
  }
  return null
}

export async function setPin(userId: string, pin: string): Promise<void> {
  const problem = pinProblem(pin)
  if (problem) throw new Error(problem)
  const salt = globalThis.crypto.getRandomValues(new Uint8Array(16))
  const rec: PinRecord = { v: 1, userId, salt: toHex(salt), hash: await derive(pin, salt, ROUNDS), rounds: ROUNDS }
  writeJson(KEY, rec)
  wrong = 0
  lastEntry = Date.now()
  bump()
}

export type PinResult = { ok: true } | { ok: false; left: number } | { ok: false; left: 0; signedOut: true }

export async function checkPin(userId: string, pin: string): Promise<PinResult> {
  const rec = record()
  if (!rec || rec.userId !== userId) return { ok: false, left: 0, signedOut: true }
  const good = (await derive(pin, fromHex(rec.salt), rec.rounds)) === rec.hash
  if (good) {
    wrong = 0
    lastEntry = Date.now()
    return { ok: true }
  }
  wrong += 1
  if (wrong >= MAX_TRIES) {
    wrong = 0
    clearPin()
    await signOutBecause('Too many wrong PIN tries, so Audity signed you out. Sign in again to carry on.')
    return { ok: false, left: 0, signedOut: true }
  }
  return { ok: false, left: MAX_TRIES - wrong }
}

/** Forget the PIN (lost PIN, too many tries, account closed). */
export function clearPin(): void {
  removeText(KEY)
  wrong = 0
  lastEntry = 0
  bump()
}

/** A second way to unlock, if the phone has a fingerprint or face plugin. None is installed today. */
interface BiometricPlugin { authenticate: (o: { reason: string }) => Promise<unknown> }
export const biometric = {
  available(): boolean {
    try {
      return Capacitor.isPluginAvailable('BiometricAuth')
    } catch {
      return false
    }
  },
  async verify(): Promise<boolean> {
    // The plugin is not in this build's dependencies, so its type is not known here; it is only called when registered.
    const plugin = (Capacitor as unknown as { Plugins: Record<string, BiometricPlugin | undefined> }).Plugins.BiometricAuth
    if (!plugin) return false
    try {
      await plugin.authenticate({ reason: 'Open Audity' })
      return true
    } catch {
      return false
    }
  },
}

// Signing out for good forgets the PIN too (a lock without a sign-in has nothing to protect).
registerWipe(clearPin)
