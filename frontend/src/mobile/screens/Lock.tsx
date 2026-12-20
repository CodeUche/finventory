/** The PIN screens: choose a PIN after signing in, and unlock after the app locked itself. */
import { useEffect, useState, type FormEvent } from 'react'
import { biometric, checkPin, MAX_TRIES, PIN_PATTERN, pinProblem, setPin } from '../pin'
import { currentUserId, unlock } from '../session'
import { finishPinAsk, usePinAsk } from '../guard'
import { SignOutButton } from './SignOutButton'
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
        <SignOutButton className="btn text" />
      </form>
    </div>
  )
}

/** The PIN box that comes up before a sale, a payment, a removal or "sign out everywhere" when the PIN was typed over a minute ago. */
export function PinPrompt() {
  const ask = usePinAsk()
  const [pin, setPinText] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  if (!ask) return null
  async function submit(e: FormEvent) {
    e.preventDefault()
    const user = currentUserId()
    if (!user || !PIN_PATTERN.test(pin)) return setError('Type your 6-digit PIN.')
    setBusy(true)
    try {
      const r = await checkPin(user, pin)
      setPinText('')
      if (r.ok) { setError(''); finishPinAsk(true) }
      else if ('signedOut' in r) { setError(''); finishPinAsk(false) }
      else setError(`That PIN is not right. ${r.left} ${r.left === 1 ? 'try' : 'tries'} left before Audity signs you out.`)
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="cover" style={{ zIndex: 90, alignItems: 'center', background: 'rgba(17,17,17,.55)' }} role="dialog" aria-modal="true" aria-label="Type your PIN">
      <form className="card stack" style={{ width: 'calc(100% - 32px)', maxWidth: 380, padding: 20, letterSpacing: 0, fontSize: 16, fontWeight: 400 }} onSubmit={(e) => void submit(e)}>
        <h1 style={{ fontSize: 20 }}>Type your PIN</h1>
        <p className="muted">To {ask.action.toLowerCase()}, please type your PIN again.</p>
        <Field label="PIN" type="password" inputMode="numeric" maxLength={6} autoComplete="off" autoFocus value={pin} onChange={(e) => setPinText(e.target.value.replace(/\D/g, ''))} />
        {error && <div className="err" role="alert">{error}</div>}
        <button className="btn primary" disabled={busy}>{busy && <span className="spin" />}Continue</button>
        <button type="button" className="btn text" onClick={() => { setError(''); finishPinAsk(false) }}>Cancel</button>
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
        <SignOutButton className="btn text" label="Forgot your PIN? Sign out" />
      </form>
    </div>
  )
}
