/** The honest list of sales and payments saved on this phone that have not reached the server yet. */
import { useState } from 'react'
import { flushQueue, removeItem, retryItem, useQueue, type QueueItem } from '../queue'
import { confirmItsYou } from '../guard'
import { Screen, toast } from '../ui'
import { day } from '../format'

function When({ at }: { at: number }) {
  return <>{day(new Date(at).toISOString())}</>
}

function ItemRow({ item }: { item: QueueItem }) {
  const [asking, setAsking] = useState(false)
  const [busy, setBusy] = useState(false)
  async function again() {
    setBusy(true)
    try {
      const r = await retryItem(item.id)
      if (r.sent) toast('Sent.')
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="row" style={{ alignItems: 'flex-start', flexWrap: 'wrap' }}>
      <span className="mid">
        <span className="t" style={{ display: 'block', whiteSpace: 'normal' }}>{item.title}</span>
        <span className="d" style={{ display: 'block', whiteSpace: 'normal' }}>{item.detail} {'·'} <When at={item.createdAt} /></span>
        {item.state === 'failed' && <span className="err" role="alert" style={{ marginTop: 8 }}>{item.error ?? 'This could not be sent.'}</span>}
      </span>
      <span className="end">
        <span className={item.state === 'failed' ? 'pill r' : 'pill y'}>{item.state === 'failed' ? 'Not sent' : 'Waiting to send'}</span>
      </span>
      <div style={{ width: '100%', display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        {item.state === 'failed' && !item.expired && <button className="btn outline" style={{ flex: 1 }} disabled={busy} onClick={() => void again()}>Try again</button>}
        {!asking && <button className="btn text" style={{ flex: 1 }} onClick={() => setAsking(true)}>Remove</button>}
        {asking && (
          <>
            <span className="cap" style={{ width: '100%' }}>This will not be sent and it will be gone from this phone. Remove it?</span>
            <button className="btn primary" style={{ flex: 1 }} onClick={() => void confirmItsYou('Remove this item').then((ok) => { if (ok) removeItem(item.id) })}>Yes, remove</button>
            <button className="btn outline" style={{ flex: 1 }} onClick={() => setAsking(false)}>Keep it</button>
          </>
        )}
      </div>
    </div>
  )
}

export default function Waiting() {
  const items = useQueue()
  const [busy, setBusy] = useState(false)
  const waiting = items.filter((i) => i.state === 'waiting').length
  async function sendNow() {
    setBusy(true)
    try {
      const r = await flushQueue()
      if (r.sent) toast(r.sent === 1 ? '1 item sent.' : `${r.sent} items sent.`)
      else if (waiting) toast('Could not send yet. They stay on this phone and we will try again.')
    } finally {
      setBusy(false)
    }
  }
  return (
    <Screen title="Waiting to send" sub={items.length ? `${items.length} on this phone` : undefined} backButton noTabs>
      <p className="muted">Sales and payments you saved without a signal wait here. They stay on this phone until the server has them. Each one is sent only once.</p>
      {items.length === 0 ? <div className="empty">Nothing is waiting. Everything has been sent.</div> : (
        <>
          <div className="card">{items.map((i) => <ItemRow key={i.id} item={i} />)}</div>
          {waiting > 0 && <button className="btn primary" disabled={busy} onClick={() => void sendNow()}>{busy && <span className="spin" />}Send now</button>}
        </>
      )}
    </Screen>
  )
}
