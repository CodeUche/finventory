/** Forgot password: ask for a code by email, then type the code and a new password. */
import { useState, type FormEvent } from 'react'
import { anonymousPost } from '../session'
import { errorText, Field } from '../ui'

export const MIN_PASSWORD = 10

export default function ForgotPassword(props: { startEmail: string; onDone: (text: string) => void; onCancel: () => void }) {
  const [step, setStep] = useState<'email' | 'code'>('email')
  const [email, setEmail] = useState(props.startEmail)
  const [code, setCode] = useState('')
  const [next, setNext] = useState('')
  const [again, setAgain] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function ask(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      await anonymousPost('/mobile/auth/password-reset/', { email: email.trim().toLowerCase() })
      setStep('code')
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  async function change(e: FormEvent) {
    e.preventDefault()
    setError('')
    if (!/^\d{6}$/.test(code.trim())) return setError('Type the 6-digit code from your email.')
    if (next.length < MIN_PASSWORD) return setError(`Your new password needs at least ${MIN_PASSWORD} characters.`)
    if (next !== again) return setError('The two passwords are not the same.')
    setBusy(true)
    try {
      await anonymousPost('/mobile/auth/password-reset/confirm/', {
        email: email.trim().toLowerCase(), code: code.trim(), new_password: next, confirm_password: again,
      })
      props.onDone('Your password was changed. Every phone was signed out. Sign in with your new password.')
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="auth">
      <div className="brand">AUDITY</div>
      {step === 'email' ? (
        <form className="card stack" onSubmit={ask}>
          <h1>Forgot your password?</h1>
          <p className="muted">Type your email. If it is on Audity, we send you a 6-digit code.</p>
          <Field label="Email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoCapitalize="none" autoComplete="username" required />
          {error && <div className="err" role="alert">{error}</div>}
          <button className="btn primary" disabled={busy}>{busy && <span className="spin" />}Send me a code</button>
          <button type="button" className="btn text" onClick={props.onCancel}>Back to sign in</button>
        </form>
      ) : (
        <form className="card stack" onSubmit={change}>
          <h1>Check your email</h1>
          <p className="muted">If that email is on Audity, a 6-digit code is on its way. It works for 15 minutes.</p>
          <Field label="6-digit code" value={code} onChange={(e) => setCode(e.target.value)} inputMode="numeric" maxLength={6} autoComplete="one-time-code" required />
          <Field label="New password" type="password" value={next} onChange={(e) => setNext(e.target.value)} autoComplete="new-password" required />
          <Field label="Type the new password again" type="password" value={again} onChange={(e) => setAgain(e.target.value)} autoComplete="new-password" required />
          <p className="cap">At least {MIN_PASSWORD} characters.</p>
          {error && <div className="err" role="alert">{error}</div>}
          <button className="btn primary" disabled={busy}>{busy && <span className="spin" />}Change password</button>
          <button type="button" className="btn text" onClick={() => { setStep('email'); setError('') }}>Send the code again</button>
          <button type="button" className="btn text" onClick={props.onCancel}>Back to sign in</button>
        </form>
      )}
    </div>
  )
}
