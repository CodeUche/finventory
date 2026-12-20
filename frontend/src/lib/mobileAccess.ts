/**
 * Logic for Settings > Mobile access (who may use the Audity phone app, and how much).
 * Pure functions only, so they can be tested without a screen. The server (apps/mobile) is the
 * judge of every rule here; these helpers only decide what to show and which words to use.
 */
import type { MobileAccessMember, MobileLevel } from '@/types'

export const MOBILE_LEVELS: MobileLevel[] = ['off', 'view', 'full']

export const MOBILE_LEVEL_LABEL: Record<MobileLevel, string> = {
  off: 'Off',
  view: 'View only',
  full: 'Full',
}

const RANK: Record<MobileLevel, number> = { off: 0, view: 1, full: 2 }

/** True when the change gives the person more power (the server then wants a password). */
export function isRaise(from: MobileLevel, to: MobileLevel): boolean {
  return RANK[to] > RANK[from]
}

export function isLower(from: MobileLevel, to: MobileLevel): boolean {
  return RANK[to] < RANK[from]
}

/**
 * Why this row cannot be changed by the person using the screen, or null when it can.
 * Mirrors the server: roles that never use a phone, and "an admin cannot change an owner or an admin".
 */
export function changeBlockReason(actorRole: string | null | undefined, target: MobileAccessMember): string | null {
  if (!target.can_use_phone) {
    return 'This kind of account cannot use the phone app.'
  }
  if (actorRole === 'admin' && (target.role === 'owner' || target.role === 'admin')) {
    return 'Only the owner can change phone access for an owner or an admin.'
  }
  return null
}

/** A business on a partner plan cannot use the phone app at all (the server refuses sign-in). */
export function isPartnerPlan(planName: string | null | undefined): boolean {
  return !!planName && planName.toLowerCase().startsWith('partner')
}

export function countOnPhone(members: MobileAccessMember[]): number {
  return members.filter((m) => m.mobile_level !== 'off').length
}

/** Role as people say it ("accountant" becomes "Accountant"). */
export function roleLabel(role: string): string {
  const spaced = role.replace(/_/g, ' ')
  return spaced.charAt(0).toUpperCase() + spaced.slice(1)
}

export function displayName(m: Pick<MobileAccessMember, 'name' | 'email'>): string {
  return m.name?.trim() || m.email
}

/** One plain sentence for the confirm step when lowering. */
export function lowerConfirmText(m: MobileAccessMember, to: MobileLevel): string {
  const who = displayName(m)
  if (to === 'off') {
    return `Turn off the phone app for ${who}?\n\nThey will not be able to use Audity on their phone for this business. This takes effect within seconds. You can turn it back on at any time.`
  }
  return `Change ${who} to View only?\n\nThey will still be able to look at things on their phone, but not add anything. This takes effect within seconds.`
}

interface ApiErrorShape {
  code?: string
  message?: string
}

function errorBody(err: unknown): { status: number | undefined; code: string | undefined; message: string | undefined } {
  const e = err as {
    response?: { status?: number; data?: { error?: ApiErrorShape | string; detail?: string } }
    code?: string
  }
  const status = e?.response?.status
  const apiErr = e?.response?.data?.error
  if (apiErr && typeof apiErr === 'object') return { status, code: apiErr.code, message: apiErr.message }
  if (typeof apiErr === 'string') return { status, code: undefined, message: apiErr }
  return { status, code: undefined, message: e?.response?.data?.detail }
}

/** True when the server said the typed password or code was wrong, so the box can stay open for another go. */
export function isRetryableProofError(err: unknown): boolean {
  const { code } = errorBody(err)
  return code === 'wrong_password' || code === 'invalid_code'
}

/** True when asking again is pointless for now (locked, or too many tries). */
export function isLockedOut(err: unknown): boolean {
  const { status, code } = errorBody(err)
  return code === 'account_locked' || code === 'too_many_attempts' || status === 429
}

/**
 * Plain-language text for any refusal from the Mobile access endpoints.
 * Never shows server codes, and never mentions a website (Audity has desktop and phone only).
 */
export function mobileAccessErrorMessage(err: unknown, fallback = 'Something went wrong. Please try again.'): string {
  const e = err as { response?: unknown; code?: string }
  if (!e?.response || e?.code === 'ERR_NETWORK') {
    return 'Audity could not reach the server. Check your internet connection and try again.'
  }
  const { status, code, message } = errorBody(err)
  switch (code) {
    case 'wrong_password':
      return 'That password is not right. Type the password you use to sign in to Audity.'
    case 'invalid_code':
      return 'That code is not right. Use the current code from your authenticator app, or one of your backup codes.'
    case 'account_locked':
      return 'Your account is locked for a short time after too many wrong tries. Please wait a few minutes and try again.'
    case 'too_many_attempts':
      return 'Too many tries. For safety, you can raise phone access again in about an hour. Lowering it still works now.'
    case 'only_owner_can_change':
      return 'Only the owner can change phone access for an owner or an admin.'
    case 'role_cannot_use_phone':
      return 'This kind of account cannot use the phone app.'
    case 'mobile_not_available_for_account':
      return 'The phone app is not available for partner accounts or for businesses on a partner plan.'
    case 'invalid_level':
      return 'That choice is not valid. Please pick Off, View only or Full.'
    case 'not_found':
      return 'This person is no longer in the business. The list will refresh.'
    default:
      break
  }
  if (status === 429) return 'Too many tries. Please wait a little while and try again.'
  if (status === 403) return 'Only the owner or an admin can change phone access.'
  if (status === 404) return 'This person is no longer in the business. The list will refresh.'
  if (status && status >= 500) return 'Audity had a problem on the server. Please try again in a moment.'
  return message && message.length < 200 ? message : fallback
}

// ── Phone sessions (owner/admin view of one person's signed-in phones) ──

export function platformLabel(p: string): string {
  return p === 'ios' ? 'iPhone' : p === 'android' ? 'Android' : 'Phone'
}

/** "Samsung Galaxy A15" or, when the phone gave no name, "Android phone". */
export function deviceLabel(s: { device_name: string; platform: string }): string {
  return s.device_name?.trim() || `${platformLabel(s.platform)} phone`
}

/** Plain "last used" text. Never signed-in-and-used gives "Not used yet". */
export function lastUsedText(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return 'Not used yet'
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return 'Not used yet'
  const minutes = Math.floor((now - t) / 60_000)
  if (minutes < 1) return 'Just now'
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? '' : 's'} ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} hour${hours === 1 ? '' : 's'} ago`
  const days = Math.floor(hours / 24)
  return `${days} day${days === 1 ? '' : 's'} ago`
}

export function revokeOneConfirmText(who: string, s: { device_name: string; platform: string }): string {
  return `Sign ${who} out of ${deviceLabel(s)}?\n\nThat phone will be signed out within seconds and must sign in again with a password. Their phone access level stays the same.`
}

export function revokeAllConfirmText(who: string, count: number): string {
  return `Sign ${who} out of ${count === 1 ? 'their 1 phone' : `all ${count} phones`}?\n\nEvery phone will be signed out within seconds and must sign in again. Their phone access level stays the same. To stop them using the phone app, set their access to Off.`
}

/**
 * Why the actor cannot sign out this person's phones, or null when they can.
 * Same rule as the level buttons: an admin cannot act on an owner or another admin.
 */
export function sessionBlockReason(actorRole: string | null | undefined, target: Pick<MobileAccessMember, 'role'>): string | null {
  if (actorRole === 'admin' && (target.role === 'owner' || target.role === 'admin')) {
    return 'Only the owner can sign out the phones of an owner or an admin.'
  }
  return null
}

/** Error text for the sign out calls (the shared text talks about changing access, which does not fit here). */
export function sessionsErrorMessage(err: unknown, fallback?: string): string {
  if (errorBody(err).code === 'only_owner_can_change') {
    return 'Only the owner can sign out the phones of an owner or an admin.'
  }
  return mobileAccessErrorMessage(err, fallback)
}
