/** Sign in with email and password, then the 2-step code when asked. Also forgot password. */
import { useState, type FormEvent } from 'react'
import { cancelCode, clearNotice, signIn, useNotice, verifyCode } from '../session'
import { replace } from '../nav'
import { errorText, Field } from '../ui'
import ForgotPassword from './ForgotPassword'

export const SIGN_IN_NOTE = 'Sign in needs internet. Once in, you can keep recording sales and they send when you are back online.'

export default function SignIn() {
  const notice = useNotice()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [askCode, setAskCode] = useState(false)
  const [code, setCode] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [forgot, setForgot] = useState(false)
  const [done, setDone] = useState('')

  async function submit(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError('')
    clearNotice()
    try {
      if (askCode) {
        await verifyCode(code.trim())
      } else {
        const step = await signIn(email.trim().toLowerCase(), password)
        setPassword('')
        if (step === 'code') { setAskCode(true); return }
      }
      replace({ name: 'home' })
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  if (forgot) {
    return (
      <ForgotPassword
        startEmail={email}
        onDone={(text) => { setForgot(false); setDone(text); setPassword('') }}
        onCancel={() => setForgot(false)}
      />
    )
  }

  return (
    <div className="auth">
      <div className="brand">AUDITY</div>
      <form className="card stack" onSubmit={submit}>
        {askCode ? (
          <>
            <h1>Enter your code</h1>
            <p className="muted">Open your authenticator app and type the 6-digit code. A backup code also works.</p>
            <Field label="Code" value={code} onChange={(e) => setCode(e.target.value)} autoComplete="one-time-code" inputMode="text" autoFocus required />
          </>
        ) : (
          <>
            <h1>Sign in</h1>
            <p className="muted">Welcome back. Your business is waiting.</p>
            {done && <div className="note" role="status">{done}</div>}
            {notice && <div className="note" role="status">{notice}</div>}
            <Field label="Email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoCapitalize="none" autoComplete="username" required />
            <Field label="Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" required />
          </>
        )}
        {error && <div className="err" role="alert">{error}</div>}
        <button className="btn primary" disabled={busy}>
          {busy && <span className="spin" />}{askCode ? 'Verify' : 'Sign in'}
        </button>
        {askCode ? (
          <button type="button" className="btn text" onClick={() => { cancelCode(); setAskCode(false); setCode(''); setError('') }}>Back to sign in</button>
        ) : (
          <button type="button" className="btn text" onClick={() => { setForgot(true); setError(''); setDone('') }}>Forgot your password?</button>
        )}
      </form>
      <p className="cap" style={{ textAlign: 'center' }}>{SIGN_IN_NOTE}</p>
    </div>
  )
}
