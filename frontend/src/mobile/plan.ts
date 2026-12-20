/** The one read-only plan line on More. Never prices, never buy or upgrade buttons. */
import type { PlanStatus } from './session'
import { day } from './format'

export const MANAGE_PLAN = 'Manage your plan on the Audity desktop app or contact support.'

export function planLine(plan: PlanStatus): string {
  if (!plan.is_active) return `Your plan has ended. ${MANAGE_PLAN}`
  const trial = plan.state === 'trial' ? ' (trial)' : ''
  const name = plan.plan_name || 'Audity'
  const ends = plan.ends_on ? `, ends on ${day(plan.ends_on)}` : ''
  return `Your plan: ${name}${trial}${ends}. ${MANAGE_PLAN}`
}
