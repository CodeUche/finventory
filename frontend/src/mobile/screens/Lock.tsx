/** The PIN screens: choose a PIN after signing in, and unlock after the app locked itself. */
import { useEffect, useState, type FormEvent } from 'react'
import { biometric, checkPin, clearPin, MAX_TRIES, PIN_PATTERN, pinProblem, setPin } from '../pin'
import { signOut, unlock } from '../session'
import { Field } from '../ui'

export function PinSetup({ userId }: { userId: string }) {
  const [pin, setPinText] = useState('')
  const [again, setAgain] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function save(e: FormEvent) {
    e.preventDefault()
    setError('')
    const problem = pinProblem(pin)
    if (problem) return setError(problem)
    if (pin !== again) return setError('The two PINs are not the same.')
    setBusy(true)
    try {
      await setPin(userId, pin)
    } catch {
      setError('The PIN could not be saved on this phone. Please try again.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="auth">
      <div className="brand">AUDITY</div>
      <form className="card stack" onSubmit={(e) => void save(e)}>
        <h1>Choose a PIN</h1>
        <p className="muted">Audity locks itself when you are away. A 6-digit PIN opens it again.</p>
        <Field label="New PIN (6 digits)" type="password" inputMode="numeric" maxLength={6} autoComplete="off" value={pin} onChange={(e) => setPinText(e.target.value.replace(/\D/g, ''))} />
        <Field label="Type the PIN again" type="password" inputMode="numeric" maxLength={6} autoComplete="off" value={again} onChange={(e) => setAgain(e.target.value.replace(/\D/g, ''))} />
        {error && <div className="err" role="alert">{error}</div>}
        <button className="btn primary" disabled={busy}>{busy && <span className="spin" />}Save PIN</button>
        <button type="button" className="btn text" onClick={() => void signOut()}>Sign out</button>
      </form>
    </div>
  )
}

export function LockScreen({ userId }: { userId: string }) {
  const [pin, setPinText] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [finger] = useState(() => biometric.available())

  useEffect(() => {
    if (finger) void biometric.verify().then((ok) => { if (ok) unlock() })
  }, [finger])

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!PIN_PATTERN.test(pin)) return setError('Type your 6-digit PIN.')
    setBusy(true)
    setError('')
    try {
      const r = await checkPin(userId, pin)
      if (r.ok) unlock()
      else if (!('signedOut' in r)) setError(`That PIN is not right. ${r.left} ${r.left === 1 ? 'try' : 'tries'} left before Audity signs you out.`)
      setPinText('')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="auth">
      <div className="brand">AUDITY</div>
      <form className="card stack" onSubmit={(e) => void submit(e)}>
        <h1>Locked</h1>
        <p className="muted">Audity locked itself because you were away. Type your PIN to carry on. After {MAX_TRIES} wrong tries you are signed out.</p>
        <Field label="PIN" type="password" inputMode="numeric" maxLength={6} autoComplete="off" autoFocus value={pin} onChange={(e) => setPinText(e.target.value.replace(/\D/g, ''))} />
        {error && <div className="err" role="alert">{error}</div>}
        <button className="btn primary" disabled={busy}>{busy && <span className="spin" />}Unlock</button>
        {finger && <button type="button" className="btn outline" onClick={() => void biometric.verify().then((ok) => { if (ok) unlock() })}>Use fingerprint</button>}
        <button type="button" className="btn text" onClick={() => { clearPin(); void signOut() }}>Forgot your PIN? Sign out</button>
      </form>
    </div>
  )
}
