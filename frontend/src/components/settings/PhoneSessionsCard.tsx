import { useCallback, useEffect, useState } from 'react'
import { Smartphone, Loader2, AlertTriangle, RefreshCw, LogOut } from 'lucide-react'
import toast from 'react-hot-toast'
import { mobileSessionsApi } from '@/services/api'
import { confirmDialog } from '@/lib/dialog'
import { useAuthStore } from '@/store/authStore'
import type { MobileAccessMember, MobilePhoneSession } from '@/types'
import {
  displayName, deviceLabel, platformLabel, lastUsedText, sessionsErrorMessage, sessionBlockReason,
  revokeOneConfirmText, revokeAllConfirmText,
} from '@/lib/mobileAccess'

/** Settings > Mobile access: see one person's signed-in phones, sign one out, or sign them all out. */
export default function PhoneSessionsCard({ members }: { members: MobileAccessMember[] }) {
  const { memberRole } = useAuthStore()
  const [personId, setPersonId] = useState('')
  const [sessions, setSessions] = useState<MobilePhoneSession[]>([])
  const [state, setState] = useState<'idle' | 'loading' | 'ready' | 'error'>('idle')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<string | null>(null)

  const person = members.find((m) => m.membership_id === personId) ?? null
  const blocked = person ? sessionBlockReason(memberRole, person) : null

  const load = useCallback(async (id: string) => {
    setState('loading')
    try {
      const { data } = await mobileSessionsApi.list(id)
      setSessions(Array.isArray(data?.results) ? data.results : [])
      setState('ready')
    } catch (err) {
      setError(sessionsErrorMessage(err, 'Could not load the phones for this person.'))
      setState('error')
    }
  }, [])

  useEffect(() => {
    if (personId) void load(personId)
    else { setSessions([]); setState('idle') }
  }, [personId, load])

  const revokeOne = async (s: MobilePhoneSession) => {
    if (!person || busy || blocked) return
    if (!(await confirmDialog(revokeOneConfirmText(displayName(person), s), { title: 'Sign this phone out?', confirmText: 'Sign it out' }))) return
    setBusy(s.id)
    try {
      await mobileSessionsApi.revoke(person.membership_id, s.id)
      toast.success(`${deviceLabel(s)} was signed out.`)
      await load(person.membership_id)
    } catch (err) {
      toast.error(sessionsErrorMessage(err))
      void load(person.membership_id)
    } finally {
      setBusy(null)
    }
  }

  const revokeAll = async () => {
    if (!person || busy || blocked || sessions.length === 0) return
    if (!(await confirmDialog(revokeAllConfirmText(displayName(person), sessions.length), { title: 'Sign out all phones?', confirmText: 'Sign them all out' }))) return
    setBusy('all')
    try {
      await mobileSessionsApi.revokeAll(person.membership_id)
      toast.success(`${displayName(person)} was signed out of every phone.`)
      await load(person.membership_id)
    } catch (err) {
      toast.error(sessionsErrorMessage(err))
      void load(person.membership_id)
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="card p-6 space-y-4" data-testid="phone-sessions-card">
      <div>
        <h3 className="text-base font-semibold text-white mb-1 flex items-center gap-2">
          <Smartphone size={16} className="text-brand-400" /> Phones signed in
        </h3>
        <p className="text-sm text-slate-400">
          See which phones a person is signed in on, and sign them out. Use this if a phone is lost or someone leaves.
        </p>
      </div>

      <div>
        <label className="label" htmlFor="phone-sessions-person">Person</label>
        <select
          id="phone-sessions-person" className="input w-full max-w-sm" value={personId}
          onChange={(e) => setPersonId(e.target.value)}
        >
          <option value="">Choose a person...</option>
          {members.filter((m) => m.can_use_phone).map((m) => (
            <option key={m.membership_id} value={m.membership_id}>{displayName(m)}</option>
          ))}
        </select>
      </div>

      {state === 'loading' && (
        <div className="flex items-center gap-2 py-4 text-slate-400 text-sm" role="status">
          <Loader2 size={16} className="animate-spin" /> Loading phones...
        </div>
      )}

      {state === 'error' && (
        <div className="flex flex-col items-start gap-3 py-2" role="alert">
          <p className="text-sm text-slate-300 flex items-center gap-2"><AlertTriangle size={16} className="text-amber-400" /> {error}</p>
          <button type="button" className="btn-secondary flex items-center gap-2" onClick={() => void load(personId)}>
            <RefreshCw size={14} /> Try again
          </button>
        </div>
      )}

      {state === 'ready' && sessions.length === 0 && (
        <p className="text-sm text-slate-400">{person ? displayName(person) : 'This person'} is not signed in on any phone.</p>
      )}

      {state === 'ready' && sessions.length > 0 && (
        <>
          {blocked && <p className="text-sm text-slate-400">{blocked}</p>}
          <ul className="divide-y divide-surface-700 border border-surface-700 rounded-xl">
            {sessions.map((s) => (
              <li key={s.id} className="flex items-center justify-between gap-3 p-3" data-testid={`phone-session-${s.id}`}>
                <div>
                  <div className="text-sm font-medium text-white">{deviceLabel(s)}</div>
                  <div className="text-xs text-slate-400">
                    {platformLabel(s.platform)}{s.app_version ? ` · app ${s.app_version}` : ''} · Last used: {lastUsedText(s.last_used_at)}
                  </div>
                </div>
                <button
                  type="button" className="btn-secondary flex items-center gap-2" disabled={!!busy || !!blocked}
                  title={blocked ?? undefined}
                  onClick={() => void revokeOne(s)}
                >
                  {busy === s.id ? <Loader2 size={14} className="animate-spin" /> : <LogOut size={14} />} Sign out
                </button>
              </li>
            ))}
          </ul>
          <button type="button" className="btn-secondary flex items-center gap-2" disabled={!!busy || !!blocked} title={blocked ?? undefined} onClick={() => void revokeAll()}>
            {busy === 'all' ? <Loader2 size={14} className="animate-spin" /> : <LogOut size={14} />} Sign out of all phones
          </button>
        </>
      )}
    </div>
  )
}
