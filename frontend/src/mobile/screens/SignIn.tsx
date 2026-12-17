/** Sign in: owners by email, team members by username, then the 2-step code when asked. */
import { useState, type FormEvent } from 'react'
import { cancelCode, signIn, verifyCode } from '../session'
import { replace } from '../nav'
import { errorText, Field } from '../ui'

export default function SignIn() {
  const [team, setTeam] = useState(false)
  const [email, setEmail] = useState('')
  const [workspace, setWorkspace] = useState('')
  const [password, setPassword] = useState('')
  const [askCode, setAskCode] = useState(false)
  const [code, setCode] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function submit(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      if (askCode) {
        await verifyCode(code.trim())
      } else {
        const step = await signIn(team
          ? { username: email.trim().toLowerCase(), org_slug: workspace.trim().toLowerCase(), password }
          : { email: email.trim().toLowerCase(), password })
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
            {team ? (
              <>
                <Field label="Username" value={email} onChange={(e) => setEmail(e.target.value)} autoCapitalize="none" autoComplete="username" required />
                <Field label="Business short name" value={workspace} onChange={(e) => setWorkspace(e.target.value)} autoCapitalize="none" placeholder="For example, ada-fabrics" required />
              </>
            ) : (
              <Field label="Email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoCapitalize="none" autoComplete="username" required />
            )}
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
          <button type="button" className="btn text" onClick={() => { setTeam(!team); setError('') }}>
            {team ? 'Business owner? Sign in with email' : 'Team member? Use your username'}
          </button>
        )}
      </form>
      <p className="cap" style={{ textAlign: 'center' }}>Test build. To reset a password or create an account, use Audity on the web.</p>
    </div>
  )
}
