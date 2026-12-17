/** Account, phone access notice and sign out. */
import { useState } from 'react'
import { lock, signOut, useSession } from '../session'
import { Screen } from '../ui'
import { KV } from '../bits'

export default function More() {
  const session = useSession()
  const [leaving, setLeaving] = useState(false)
  if (!session) return null
  const { user, org } = session
  return (
    <Screen title="More">
      <div className="card">
        <KV label="Name" value={`${user.first_name} ${user.last_name}`.trim() || user.email} />
        <KV label="Signed in as" value={user.email} />
        <KV label="Business" value={org?.name ?? ''} />
      </div>
      <div className="note">
        Phone access levels (Off, View, Full) are not active yet. In this test build the phone lets you do what your account can already do on the web.
      </div>
      <button className="btn outline" onClick={lock}>Lock now</button>
      <p className="cap">Fingerprint and PIN are not built yet, so the lock does not check who you are. You sign in again each time you open the app.</p>
      <button className="btn primary" disabled={leaving} onClick={() => { setLeaving(true); void signOut() }}>
        {leaving && <span className="spin" />}Sign out
      </button>
      <p className="cap" style={{ textAlign: 'center' }}>Audity phone app, test build</p>
    </Screen>
  )
}
