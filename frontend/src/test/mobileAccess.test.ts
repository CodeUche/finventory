import { describe, it, expect } from 'vitest'
import {
  isRaise, isLower, changeBlockReason, isPartnerPlan, countOnPhone, roleLabel, displayName,
  lowerConfirmText, mobileAccessErrorMessage, isRetryableProofError, isLockedOut,
} from '@/lib/mobileAccess'
import type { MobileAccessMember } from '@/types'

const member = (over: Partial<MobileAccessMember> = {}): MobileAccessMember => ({
  membership_id: 'm1', user_id: 'u1', name: 'Tunde Bakare', email: 'tunde@example.com',
  role: 'manager', mobile_level: 'off', can_use_phone: true, ...over,
})
const apiError = (status: number, code: string, message = 'x') => ({ response: { status, data: { error: { code, message } } } })

describe('raise and lower', () => {
  it('knows which changes give more power', () => {
    expect(isRaise('off', 'view')).toBe(true)
    expect(isRaise('off', 'full')).toBe(true)
    expect(isRaise('view', 'full')).toBe(true)
    expect(isRaise('full', 'view')).toBe(false)
    expect(isRaise('view', 'view')).toBe(false)
  })
  it('knows which changes give less power', () => {
    expect(isLower('full', 'off')).toBe(true)
    expect(isLower('view', 'off')).toBe(true)
    expect(isLower('full', 'view')).toBe(true)
    expect(isLower('off', 'view')).toBe(false)
    expect(isLower('full', 'full')).toBe(false)
  })
})

describe('changeBlockReason', () => {
  it('lets an owner change anyone who can use a phone', () => {
    expect(changeBlockReason('owner', member({ role: 'owner' }))).toBeNull()
    expect(changeBlockReason('owner', member({ role: 'admin' }))).toBeNull()
  })
  it('stops an admin changing an owner or another admin', () => {
    expect(changeBlockReason('admin', member({ role: 'owner' }))).toMatch(/only the owner/i)
    expect(changeBlockReason('admin', member({ role: 'admin' }))).toMatch(/only the owner/i)
  })
  it('lets an admin change lower roles', () => {
    expect(changeBlockReason('admin', member({ role: 'manager' }))).toBeNull()
    expect(changeBlockReason('admin', member({ role: 'staff' }))).toBeNull()
  })
  it('blocks roles that can never use a phone', () => {
    expect(changeBlockReason('owner', member({ role: 'employee', can_use_phone: false }))).toMatch(/cannot use the phone/i)
  })
})

describe('small helpers', () => {
  it('spots partner plans', () => {
    expect(isPartnerPlan('partner-agency')).toBe(true)
    expect(isPartnerPlan('Partner Reseller')).toBe(true)
    expect(isPartnerPlan('business')).toBe(false)
    expect(isPartnerPlan(null)).toBe(false)
  })
  it('counts people on a phone', () => {
    expect(countOnPhone([member(), member({ mobile_level: 'view' }), member({ mobile_level: 'full' })])).toBe(2)
    expect(countOnPhone([])).toBe(0)
  })
  it('writes roles and names for people', () => {
    expect(roleLabel('partner_contact')).toBe('Partner contact')
    expect(roleLabel('owner')).toBe('Owner')
    expect(displayName(member({ name: '  ' }))).toBe('tunde@example.com')
    expect(displayName(member())).toBe('Tunde Bakare')
  })
  it('writes a confirm sentence without jargon', () => {
    const off = lowerConfirmText(member(), 'off')
    expect(off).toMatch(/Turn off the phone app for Tunde Bakare/)
    expect(lowerConfirmText(member(), 'view')).toMatch(/View only/)
    expect(`${off} ${lowerConfirmText(member(), 'view')}`.toLowerCase()).not.toMatch(/website|web app|browser/)
  })
})

describe('mobileAccessErrorMessage', () => {
  it('explains each refusal in plain words', () => {
    expect(mobileAccessErrorMessage(apiError(400, 'wrong_password'))).toMatch(/password is not right/i)
    expect(mobileAccessErrorMessage(apiError(400, 'invalid_code'))).toMatch(/authenticator/i)
    expect(mobileAccessErrorMessage(apiError(429, 'account_locked'))).toMatch(/locked/i)
    expect(mobileAccessErrorMessage(apiError(429, 'too_many_attempts'))).toMatch(/too many tries/i)
    expect(mobileAccessErrorMessage(apiError(403, 'only_owner_can_change'))).toMatch(/only the owner/i)
    expect(mobileAccessErrorMessage(apiError(400, 'role_cannot_use_phone'))).toMatch(/cannot use the phone/i)
    expect(mobileAccessErrorMessage(apiError(403, 'mobile_not_available_for_account'))).toMatch(/partner/i)
  })
  it('handles refusals with no code', () => {
    expect(mobileAccessErrorMessage({ response: { status: 403, data: { detail: 'nope' } } })).toMatch(/owner or an admin/i)
    expect(mobileAccessErrorMessage({ response: { status: 500, data: {} } })).toMatch(/problem on the server/i)
    expect(mobileAccessErrorMessage({ response: { status: 429, data: {} } })).toMatch(/too many/i)
  })
  it('handles being offline', () => {
    expect(mobileAccessErrorMessage({ code: 'ERR_NETWORK' })).toMatch(/internet/i)
    expect(mobileAccessErrorMessage(new Error('boom'))).toMatch(/internet/i)
  })
  it('never shows a server code or mentions a website', () => {
    const codes = ['wrong_password', 'invalid_code', 'account_locked', 'too_many_attempts', 'only_owner_can_change',
      'role_cannot_use_phone', 'mobile_not_available_for_account', 'invalid_level', 'not_found']
    for (const c of codes) {
      const msg = mobileAccessErrorMessage(apiError(400, c)).toLowerCase()
      expect(msg).not.toContain('_')
      expect(msg).not.toMatch(/website|web app|browser/)
    }
  })
  it('tells which errors allow another go', () => {
    expect(isRetryableProofError(apiError(400, 'wrong_password'))).toBe(true)
    expect(isRetryableProofError(apiError(400, 'invalid_code'))).toBe(true)
    expect(isRetryableProofError(apiError(429, 'account_locked'))).toBe(false)
    expect(isLockedOut(apiError(429, 'too_many_attempts'))).toBe(true)
    expect(isLockedOut(apiError(429, 'account_locked'))).toBe(true)
    expect(isLockedOut(apiError(400, 'wrong_password'))).toBe(false)
  })
})

import { platformLabel, deviceLabel, lastUsedText, revokeOneConfirmText, revokeAllConfirmText } from '@/lib/mobileAccess'

describe('phone sessions text', () => {
  const now = Date.parse('2026-12-20T12:00:00Z')
  it('names the device, or falls back to the platform', () => {
    expect(deviceLabel({ device_name: ' Samsung A15 ', platform: 'android' })).toBe('Samsung A15')
    expect(deviceLabel({ device_name: '', platform: 'android' })).toBe('Android phone')
    expect(deviceLabel({ device_name: '', platform: 'ios' })).toBe('iPhone phone')
    expect(platformLabel('x')).toBe('Phone')
  })
  it('says when a phone was last used in plain words', () => {
    expect(lastUsedText(null, now)).toBe('Not used yet')
    expect(lastUsedText('nonsense', now)).toBe('Not used yet')
    expect(lastUsedText('2026-12-20T11:59:30Z', now)).toBe('Just now')
    expect(lastUsedText('2026-12-20T11:59:00Z', now)).toBe('1 minute ago')
    expect(lastUsedText('2026-12-20T09:00:00Z', now)).toBe('3 hours ago')
    expect(lastUsedText('2026-12-18T12:00:00Z', now)).toBe('2 days ago')
  })
  it('writes confirm text without dashes and with the person name', () => {
    const one = revokeOneConfirmText('Tunde', { device_name: 'Tecno', platform: 'android' })
    expect(one).toContain('Tunde')
    expect(one).toContain('Tecno')
    expect(revokeAllConfirmText('Tunde', 1)).toContain('their 1 phone')
    expect(revokeAllConfirmText('Tunde', 3)).toContain('all 3 phones')
    expect(one + revokeAllConfirmText('T', 2)).not.toMatch(/[\u2013\u2014]/)
  })
})
