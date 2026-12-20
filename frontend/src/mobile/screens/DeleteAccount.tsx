/**
 * Delete my account. Shows the server's own words about what is kept, handles both ways the server
 * checks it is you (authenticator code, or a code sent by email), and the sole-owner confirmation.
 * On success the person is signed out of this phone and everything of theirs on it is removed.
 */
import { useState, type FormEvent } from 'react'
import { ApiError, forgetEverything, request, useSession } from '../session'
import { clearQueueFor } from '../queue'
import { clearPin } from '../pin'
import { Busy, errorText, Failed, Field, Screen, useLoad } from '../ui'

export interface DeleteInfo {
  retention_text: string
  grace_days: number
  needs_authenticator_code: boolean
  needs_email_code: boolean
  sole_owner_of: string[]
}

type Answer = { requested: true; scheduled_for: string; grace_days: number } | { code_sent: true; code_minutes: number }

const DONE_NOTICE = (days: number) =>
  `Your account is closed. Your name and sign-in details will be removed after ${days} days. To change your mind before then, contact support.`

export default function DeleteAccount() {
  const info = useLoad('delete-info', () => request<DeleteInfo>('/mobile/account/delete/'))
  return (
    <Screen title="Delete my account" backButton noTabs>
      {info.error ? <Failed error={info.error} retry={info.reload} /> : !info.data ? <Busy /> : <DeleteForm info={info.data} />}
    </Screen>
  )
}

export function DeleteForm({ info }: { info: DeleteInfo }) {
  const session = useSession()
  const [password, setPassword] = useState('')
  const [mfa, setMfa] = useState('')
  const [emailCode, setEmailCode] = useState('')
  const [codeSent, setCodeSent] = useState(false)
  const [ack, setAck] = useState(false)
  const [needAck, setNeedAck] = useState(info.sole_owner_of.length > 0)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function send(e?: FormEvent, resend = false) {
    e?.preventDefault()
    setError('')
    if (!password) return setError('Type your password.')
    if (info.needs_authenticator_code && !mfa.trim()) return setError('Type the code from your authenticator app.')
    if (codeSent && !resend && !emailCode.trim()) return setError('Type the 6-digit code we emailed you.')
    if (needAck && !ack) return setError('Tick the box to confirm that your business and its records stay as they are.')
    setBusy(true)
    try {
      const body: Record<string, unknown> = { password }
      if (info.needs_authenticator_code) body.mfa_code = mfa.trim()
      if (codeSent && !resend) body.email_code = emailCode.trim()
      if (ack) body.acknowledge_business_kept = true
      const out = await request<Answer>('/mobile/account/delete/', { method: 'POST', body })
      if ('code_sent' in out) {
        setCodeSent(true)
        setEmailCode('')
        return
      }
      if (session) clearQueueFor(session.user.id)
      clearPin()
      forgetEverything(DONE_NOTICE(out.grace_days || info.grace_days))
    } catch (err) {
      if (err instanceof ApiError && err.code === 'sole_owner_confirmation_needed') {
        setNeedAck(true)
        setError(err.message)
      } else if (err instanceof ApiError && err.code === 'wrong_password') {
        setError('That password is not right.')
      } else {
        setError(errorText(err))
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="stack" onSubmit={(e) => void send(e)}>
      <div className="card pad"><p>{info.retention_text}</p></div>
      {needAck && (
        <label className="note" style={{ alignItems: 'flex-start' }}>
          <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} style={{ marginTop: 3 }} />
          <span>
            {info.sole_owner_of.length ? `You are the only owner of ${info.sole_owner_of.join(', ')}. ` : ''}
            I understand that my business and its records are kept as they are for {info.grace_days} days and after.
          </span>
        </label>
      )}
      <Field label="Your password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" />
      {info.needs_authenticator_code && (
        <Field label="Code from your authenticator app" value={mfa} onChange={(e) => setMfa(e.target.value)} autoComplete="one-time-code" />
      )}
      {codeSent && (
        <>
          <div className="note" role="status">We sent a 6-digit code to your email. It works for 15 minutes.</div>
          <Field label="6-digit code from your email" value={emailCode} onChange={(e) => setEmailCode(e.target.value)} inputMode="numeric" maxLength={6} autoComplete="one-time-code" />
          <button type="button" className="btn text" disabled={busy} onClick={() => void send(undefined, true)}>Send me a new code</button>
        </>
      )}
      {error && <div className="err" role="alert">{error}</div>}
      <p className="cap">Deleting signs you out of every phone straight away.</p>
      <button className="btn primary" disabled={busy}>
        {busy && <span className="spin" />}{codeSent || !info.needs_email_code ? 'Delete my account' : 'Send me a code'}
      </button>
    </form>
  )
}
