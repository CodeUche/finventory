import { useCallback, useEffect, useRef, useState } from 'react'
import { Smartphone, Loader2, AlertTriangle, Info, X, RefreshCw } from 'lucide-react'
import toast from 'react-hot-toast'
import { mobileAccessApi } from '@/services/api'
import PhoneSessionsCard from './PhoneSessionsCard'
import { confirmDialog } from '@/lib/dialog'
import { useAuthStore } from '@/store/authStore'
import type { MobileAccessMember, MobileLevel } from '@/types'
import {
  MOBILE_LEVELS, MOBILE_LEVEL_LABEL, isRaise, changeBlockReason, isPartnerPlan, countOnPhone,
  roleLabel, displayName, lowerConfirmText, mobileAccessErrorMessage, isRetryableProofError, isLockedOut,
} from '@/lib/mobileAccess'

/** Settings > Mobile access: the owner or an admin chooses each person's phone level. */
export default function MobileAccessPanel() {
  const { user, memberRole, planName } = useAuthStore()
  const [members, setMembers] = useState<MobileAccessMember[]>([])
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [loadError, setLoadError] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const [proof, setProof] = useState<{ member: MobileAccessMember; to: MobileLevel } | null>(null)

  const load = useCallback(async () => {
    setState('loading')
    try {
      const { data } = await mobileAccessApi.list()
      setMembers(Array.isArray(data?.results) ? data.results : [])
      setState('ready')
    } catch (err) {
      setLoadError(mobileAccessErrorMessage(err, 'Could not load the list of people.'))
      setState('error')
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const replaceMember = (updated: MobileAccessMember) =>
    setMembers((prev) => prev.map((m) => (m.membership_id === updated.membership_id ? updated : m)))

  const pick = async (m: MobileAccessMember, to: MobileLevel) => {
    if (to === m.mobile_level || busyId) return
    if (isRaise(m.mobile_level, to)) {
      setProof({ member: m, to })
      return
    }
    if (!(await confirmDialog(lowerConfirmText(m, to), { title: 'Lower phone access?', confirmText: 'Yes, lower it' }))) return
    setBusyId(m.membership_id)
    try {
      const { data } = await mobileAccessApi.setLevel(m.membership_id, { mobile_level: to })
      replaceMember(data)
      toast.success(`${displayName(m)} is now set to ${MOBILE_LEVEL_LABEL[to]}.`)
    } catch (err) {
      toast.error(mobileAccessErrorMessage(err))
      void load()
    } finally {
      setBusyId(null)
    }
  }

  const partner = isPartnerPlan(planName)

  return (
    <div className="space-y-5 max-w-4xl">
      <div className="card p-6 space-y-4">
        <div>
          <h3 className="text-base font-semibold text-white mb-1 flex items-center gap-2">
            <Smartphone size={16} className="text-brand-400" /> Mobile access
          </h3>
          <p className="text-sm text-slate-400">
            Choose who can use the Audity phone app for this business, and what they can do there.
            These choices are made here on the desktop app, never on a phone.
            {state === 'ready' && members.length > 0 && (
              <> {countOnPhone(members)} of {members.length} {members.length === 1 ? 'person' : 'people'} can use the phone app now.</>
            )}
          </p>
        </div>

        {partner && (
          <div className="flex items-start gap-2 p-3 rounded-xl bg-amber-500/10 border border-amber-500/30 text-sm text-amber-200" role="note">
            <AlertTriangle size={16} className="mt-0.5 shrink-0" />
            <span>Partner and reseller accounts cannot use the phone app. You can still save choices here, but nobody in this business will be able to sign in on a phone.</span>
          </div>
        )}

        <div className="flex items-start gap-2 p-3 rounded-xl bg-surface-800 border border-surface-700 text-sm text-slate-300" role="note">
          <Info size={16} className="mt-0.5 shrink-0 text-brand-400" />
          <span>Everyone starts with the phone app turned off. Raising someone&rsquo;s access asks for your password{user?.mfa_enabled ? ' and a code from your authenticator app' : ''}. Lowering it does not.</span>
        </div>

        {state === 'loading' && (
          <div className="flex items-center justify-center gap-2 py-10 text-slate-400 text-sm" role="status">
            <Loader2 size={18} className="animate-spin" /> Loading people...
          </div>
        )}

        {state === 'error' && (
          <div className="flex flex-col items-center gap-3 py-8 text-center" role="alert">
            <AlertTriangle size={22} className="text-amber-400" />
            <p className="text-sm text-slate-300 max-w-md">{loadError}</p>
            <button type="button" className="btn-secondary flex items-center gap-2" onClick={() => void load()}>
              <RefreshCw size={14} /> Try again
            </button>
          </div>
        )}

        {state === 'ready' && members.length === 0 && (
          <p className="py-8 text-center text-sm text-slate-400">
            There is nobody to show yet. People you add to your team will appear here, with their phone access turned off.
          </p>
        )}

        {state === 'ready' && members.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs text-slate-400 border-b border-surface-700">
                  <th className="py-2 pr-3 font-medium">Person</th>
                  <th className="py-2 px-3 font-medium">Phone access</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-surface-700">
                {members.map((m) => {
                  const blocked = changeBlockReason(memberRole, m)
                  const busy = busyId === m.membership_id
                  const isYou = m.user_id === user?.id
                  return (
                    <tr key={m.membership_id} data-testid={`mobile-row-${m.email}`}>
                      <td className="py-3 pr-3 align-middle">
                        <div className="font-medium text-white">
                          {displayName(m)}
                          {isYou && <span className="ml-2 text-xs px-2 py-0.5 rounded-full bg-brand-500/15 text-brand-400">You</span>}
                        </div>
                        <div className="text-xs text-slate-400">{roleLabel(m.role)} · {m.email}</div>
                      </td>
                      <td className="py-3 px-3 align-middle">
                        <div className="flex items-center gap-3">
                          <div
                            role="radiogroup"
                            aria-label={`Phone access for ${displayName(m)}`}
                            className="inline-flex rounded-lg border border-surface-700 overflow-hidden"
                          >
                            {MOBILE_LEVELS.map((lvl) => {
                              const on = m.mobile_level === lvl
                              return (
                                <button
                                  key={lvl}
                                  type="button"
                                  role="radio"
                                  aria-checked={on}
                                  disabled={!!blocked || busy}
                                  title={blocked ?? undefined}
                                  onClick={() => void pick(m, lvl)}
                                  className={`px-3.5 py-1.5 text-[13px] border-r border-surface-700 last:border-r-0 transition-colors disabled:cursor-not-allowed ${
                                    on ? 'bg-brand-600 text-white font-medium' : 'text-slate-300 hover:bg-surface-800'
                                  } ${(blocked || busy) && !on ? 'opacity-40' : ''}`}
                                >
                                  {MOBILE_LEVEL_LABEL[lvl]}
                                </button>
                              )
                            })}
                          </div>
                          {busy && <Loader2 size={15} className="animate-spin text-slate-400" aria-label="Saving" />}
                          {blocked && <span className="text-xs text-slate-500 max-w-[16rem]">{blocked}</span>}
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card p-6">
        <h3 className="text-base font-semibold text-white mb-3">What each level means</h3>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-sm">
          <div className="rounded-xl border border-surface-700 p-4">
            <p className="font-medium text-white mb-1">Off</p>
            <ul className="list-disc pl-5 text-slate-400 space-y-1"><li>Cannot sign in on a phone for this business</li></ul>
          </div>
          <div className="rounded-xl border border-surface-700 p-4">
            <p className="font-medium text-white mb-1">View only</p>
            <ul className="list-disc pl-5 text-slate-400 space-y-1"><li>Can look at invoices, customers, stock, expenses and reports</li><li>Cannot add or change anything</li></ul>
          </div>
          <div className="rounded-xl border border-surface-700 p-4">
            <p className="font-medium text-white mb-1">Full</p>
            <ul className="list-disc pl-5 text-slate-400 space-y-1"><li>Everything in View only</li><li>Can add new customers and products</li><li>Shown as made on a phone in the audit trail</li></ul>
          </div>
        </div>
        <p className="text-sm text-slate-400 mt-4">
          What each person sees on the phone is still limited by their role and the permissions you set under Team.
          Payroll, tax filing, year close, bank reconciliation and deep settings stay on the desktop app only.
          Partner and reseller accounts cannot use the phone app at all.
        </p>
      </div>

      {state === 'ready' && members.length > 0 && <PhoneSessionsCard members={members} />}

      {proof && (
        <ProofDialog
          member={proof.member}
          to={proof.to}
          needsCode={!!user?.mfa_enabled}
          onClose={() => setProof(null)}
          onDone={(updated) => {
            replaceMember(updated)
            setProof(null)
            toast.success(`${displayName(updated)} is now set to ${MOBILE_LEVEL_LABEL[updated.mobile_level]}.`)
          }}
          onFailed={(err) => {
            setProof(null)
            toast.error(mobileAccessErrorMessage(err))
            void load()
          }}
        />
      )}
    </div>
  )
}

function ProofDialog({ member, to, needsCode, onClose, onDone, onFailed }: {
  member: MobileAccessMember
  to: MobileLevel
  needsCode: boolean
  onClose: () => void
  onDone: (m: MobileAccessMember) => void
  onFailed: (err: unknown) => void
}) {
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const pwRef = useRef<HTMLInputElement>(null)

  useEffect(() => { pwRef.current?.focus() }, [])
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy) onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [busy, onClose])

  const canSubmit = password.length > 0 && (!needsCode || code.trim().length > 0) && !busy

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!canSubmit) return
    setBusy(true)
    setError('')
    try {
      const body: { mobile_level: string; password: string; mfa_code?: string } = { mobile_level: to, password }
      if (needsCode) body.mfa_code = code.trim()
      const { data } = await mobileAccessApi.setLevel(member.membership_id, body)
      onDone(data)
    } catch (err) {
      if (isRetryableProofError(err) && !isLockedOut(err)) {
        setError(mobileAccessErrorMessage(err))
        setPassword('')
        setCode('')
        setBusy(false)
        pwRef.current?.focus()
      } else {
        onFailed(err)
      }
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4" onClick={() => { if (!busy) onClose() }}>
      <form
        role="dialog"
        aria-modal="true"
        aria-labelledby="mobile-proof-title"
        className="w-full max-w-md bg-surface-900 border border-surface-700 rounded-2xl p-5 space-y-4"
        onClick={(e) => e.stopPropagation()}
        onSubmit={(e) => void submit(e)}
      >
        <div className="flex items-start justify-between">
          <h3 id="mobile-proof-title" className="text-base font-semibold text-white">Confirm with your password</h3>
          <button type="button" onClick={onClose} disabled={busy} className="text-slate-400 hover:text-white" aria-label="Close"><X size={18} /></button>
        </div>
        <p className="text-sm text-slate-400">
          You are giving {displayName(member)} more power on their phone: <b className="text-slate-200">{MOBILE_LEVEL_LABEL[member.mobile_level]}</b> to <b className="text-slate-200">{MOBILE_LEVEL_LABEL[to]}</b>.
          Type your own password to continue.
        </p>
        <div>
          <label className="label" htmlFor="mobile-proof-password">Your password</label>
          <input
            id="mobile-proof-password" ref={pwRef} type="password" autoComplete="current-password"
            className="input w-full" value={password} onChange={(e) => setPassword(e.target.value)} disabled={busy}
          />
        </div>
        {needsCode && (
          <div>
            <label className="label" htmlFor="mobile-proof-code">Code from your authenticator app</label>
            <input
              id="mobile-proof-code" type="text" inputMode="numeric" autoComplete="one-time-code"
              className="input w-full" value={code} onChange={(e) => setCode(e.target.value)} disabled={busy}
            />
            <p className="text-xs text-slate-500 mt-1">You can also use one of your backup codes.</p>
          </div>
        )}
        {error && <p className="text-sm text-red-400" role="alert">{error}</p>}
        <div className="flex justify-end gap-2 pt-1">
          <button type="button" className="btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="submit" className="btn-primary flex items-center gap-2" disabled={!canSubmit}>
            {busy && <Loader2 size={14} className="animate-spin" />} Confirm and save
          </button>
        </div>
      </form>
    </div>
  )
}
