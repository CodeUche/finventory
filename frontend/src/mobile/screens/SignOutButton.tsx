/** A sign out button that first warns when sales or payments saved on this phone have not been sent yet. */
import { useState } from 'react'
import { flushQueue, unsentCount } from '../queue'
import { currentUserId, signOut } from '../session'

export function SignOutButton({ className = 'btn primary', label = 'Sign out' }: { className?: string; label?: string }) {
  const [count, setCount] = useState(0)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')

  function start() {
    const user = currentUserId()
    const n = user ? unsentCount(user) : 0
    if (n === 0) { setBusy(true); void signOut(); return }
    setCount(n)
  }
  async function sendFirst() {
    setBusy(true)
    setNote('')
    try {
      await flushQueue()
      const user = currentUserId()
      const left = user ? unsentCount(user) : 0
      if (left === 0) { void signOut(); return }
      setCount(left)
      setNote('Could not send them yet. They are still on this phone.')
    } finally {
      setBusy(false)
    }
  }

  if (count > 0) {
    return (
      <div className="card pad stack" role="alertdialog" aria-label="Unsent items">
        <p>{count === 1 ? '1 sale or payment has' : `${count} sales or payments have`} not been sent yet and will be lost. Send them first?</p>
        {note && <div className="err" role="alert">{note}</div>}
        <button type="button" className="btn primary" disabled={busy} onClick={() => void sendFirst()}>{busy && <span className="spin" />}Send now</button>
        <button type="button" className="btn outline" disabled={busy} onClick={() => { setBusy(true); void signOut() }}>Sign out anyway</button>
        <button type="button" className="btn text" disabled={busy} onClick={() => { setCount(0); setNote('') }}>Cancel</button>
      </div>
    )
  }
  return <button type="button" className={className} disabled={busy} onClick={start}>{busy && <span className="spin" />}{label}</button>
}
