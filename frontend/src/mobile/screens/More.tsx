/** Account, phone access, plan, waiting items, lock and sign out. */
import { useState } from 'react'
import { go } from '../nav'
import { leaveBusiness, lock, loadPlan, signOut, signOutEverywhere, useSession } from '../session'
import { VIEW_TEXT, APP_VERSION } from '../config'
import { planLine } from '../plan'
import { useQueue } from '../queue'
import { errorText, Screen, useLoad } from '../ui'
import { KV } from '../bits'

export default function More() {
  const session = useSession()
  const waiting = useQueue()
  const plan = useLoad(`plan-${session?.org?.id ?? ''}`, loadPlan)
  const [leaving, setLeaving] = useState(false)
  const [asking, setAsking] = useState(false)
  const [error, setError] = useState('')
  if (!session) return null
  const { user, org } = session
  const several = session.businesses.filter((b) => !b.blocked && b.mobile_level !== 'off').length > 1

  async function everywhere() {
    setError('')
    setLeaving(true)
    try {
      await signOutEverywhere()
    } catch (e) {
      setError(errorText(e))
      setLeaving(false)
      setAsking(false)
    }
  }

  return (
    <Screen title="More">
      <div className="card">
        <KV label="Name" value={`${user.first_name} ${user.last_name}`.trim() || user.email} />
        <KV label="Signed in as" value={user.email} />
        <KV label="Business" value={org?.name ?? ''} />
        <KV label="Phone access" value={session.level === 'full' ? 'Full' : session.level === 'view' ? 'View only' : 'Off'} />
      </div>
      {session.level === 'view' && <div className="note">{VIEW_TEXT}</div>}
      <p className="muted" role="status">
        {plan.data ? planLine(plan.data) : plan.loading ? 'Looking up your plan...' : 'Your plan could not be shown right now. Manage your plan on the Audity desktop app or contact support.'}
      </p>
      {waiting.length > 0 && (
        <button className="btn outline" onClick={() => go({ name: 'waiting' })}>{waiting.length} waiting to send</button>
      )}
      {several && <button className="btn outline" onClick={leaveBusiness}>Change business</button>}
      <button className="btn outline" onClick={() => go({ name: 'phones' })}>Your phones</button>
      <button className="btn outline" onClick={lock}>Lock now</button>
      <p className="cap">Audity locks itself after 5 minutes without a touch. Your 6-digit PIN opens it again.</p>
      <button className="btn primary" disabled={leaving} onClick={() => { setLeaving(true); void signOut() }}>
        {leaving && <span className="spin" />}Sign out
      </button>
      {waiting.length > 0 && <p className="cap">Items waiting to send stay on this phone and go out after you sign in again.</p>}
      {!asking ? (
        <button className="btn outline" onClick={() => setAsking(true)}>Sign out everywhere</button>
      ) : (
        <div className="card pad stack">
          <p>This signs you out of every phone you use with Audity, this one too. Continue?</p>
          <button className="btn primary" disabled={leaving} onClick={() => void everywhere()}>{leaving && <span className="spin" />}Yes, sign out everywhere</button>
          <button className="btn text" disabled={leaving} onClick={() => setAsking(false)}>No, stay signed in</button>
        </div>
      )}
      {error && <div className="err" role="alert">{error}</div>}
      <button className="btn text" onClick={() => go({ name: 'delete-account' })}>Delete my account</button>
      <p className="cap" style={{ textAlign: 'center' }}>Audity phone app {APP_VERSION}</p>
    </Screen>
  )
}
