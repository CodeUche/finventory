/** The phones signed in to this account, with a way to sign any other one out. */
import { useState } from 'react'
import { listMyPhones, signOutPhone } from '../session'
import { Busy, errorText, Failed, Screen, toast, useLoad } from '../ui'
import { day } from '../format'

export default function Phones() {
  const phones = useLoad('my-phones', listMyPhones)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  async function out(id: string) {
    setBusy(id)
    setError('')
    try {
      await signOutPhone(id)
      toast('That phone was signed out.')
      phones.reload()
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy('')
    }
  }
  return (
    <Screen title="Your phones" backButton noTabs>
      <p className="muted">These phones are signed in to your Audity account.</p>
      {error && <div className="err" role="alert">{error}</div>}
      {phones.error ? <Failed error={phones.error} retry={phones.reload} /> : !phones.data ? <Busy /> : (
        <div className="card">
          {phones.data.results.map((p) => (
            <div className="row" key={p.id}>
              <span className="mid">
                <span className="t" style={{ display: 'block' }}>{p.device_name || 'Phone'}{p.is_this_phone ? ' (this phone)' : ''}</span>
                <span className="d" style={{ display: 'block' }}>Signed in {day(p.signed_in_at)}{p.last_used_at ? `, last used ${day(p.last_used_at)}` : ''}</span>
              </span>
              {!p.is_this_phone && <button className="btn outline" style={{ width: 'auto', minHeight: 40 }} disabled={busy === p.id} onClick={() => void out(p.id)}>Sign out</button>}
            </div>
          ))}
        </div>
      )}
    </Screen>
  )
}
