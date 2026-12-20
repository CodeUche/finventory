/** Shared screen pieces. */
import { Component, useCallback, useEffect, useState, type InputHTMLAttributes, type ReactNode } from 'react'
import { ArrowLeft } from '@phosphor-icons/react/dist/csr/ArrowLeft'
import { MagnifyingGlass } from '@phosphor-icons/react/dist/csr/MagnifyingGlass'
import { ApiError } from './session'
import { back } from './nav'

export function Screen(props: { title: string; sub?: string; backButton?: boolean; action?: ReactNode; children: ReactNode; noTabs?: boolean }) {
  return (
    <>
      <header className="top">
        <div className="bar">
          {props.backButton && (
            <button className="ibtn" aria-label="Back" onClick={back}><ArrowLeft size={24} /></button>
          )}
          <h1 className="title">
            {props.title}
            {props.sub && <span className="sub">{props.sub}</span>}
          </h1>
          {props.action}
        </div>
      </header>
      <main className={props.noTabs ? 'page no-tabs stack' : 'page stack'}>{props.children}</main>
    </>
  )
}

export interface Loaded<T> {
  data: T | null
  error: string
  loading: boolean
  reload: () => void
}

/** Load once per key; a newer key always wins over a slower older answer. */
export function useLoad<T>(key: string, load: () => Promise<T>): Loaded<T> {
  const [state, setState] = useState<{ key: string; data: T | null; error: string; loading: boolean }>(
    { key, data: null, error: '', loading: true })
  const [turn, setTurn] = useState(0)
  useEffect(() => {
    let live = true
    setState((s) => ({ key, data: s.key === key ? s.data : null, error: '', loading: true }))
    load().then(
      (data) => { if (live) setState({ key, data, error: '', loading: false }) },
      (e: unknown) => { if (live) setState({ key, data: null, error: errorText(e), loading: false }) },
    )
    return () => { live = false }
    // `load` is rebuilt on every render; the key says when the request really changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, turn])
  const reload = useCallback(() => setTurn((t) => t + 1), [])
  return { data: state.data, error: state.error, loading: state.loading, reload }
}

export function errorText(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.code === 'mobile_level_too_low') return 'Your phone access does not allow this. Ask the business owner to give you Full phone access in the Audity desktop app.'
    if (e.code === 'mobile_endpoint_not_allowed') return 'This is not available in the phone app. Use the Audity desktop app for this.'
    if (e.code) return e.message
    return e.status === 403 ? 'Your account is not allowed to see or do this. Ask the business owner.' : e.message
  }
  return 'Something went wrong. Please try again.'
}

export function Busy() {
  return <div className="loading" role="status" aria-label="Loading"><span className="spin" /></div>
}

export function Failed({ error, retry }: { error: string; retry: () => void }) {
  return (
    <div className="stack">
      <div className="err" role="alert">{error}</div>
      <button className="btn outline" onClick={retry}>Try again</button>
    </div>
  )
}

export function Field(props: { label: string } & InputHTMLAttributes<HTMLInputElement>) {
  const { label, ...input } = props
  return (
    <div className="fld">
      <label>{label}<input className="inp" style={{ display: 'block', marginTop: 6 }} {...input} /></label>
    </div>
  )
}

export function Search({ value, onChange, placeholder }: { value: string; onChange: (v: string) => void; placeholder: string }) {
  return (
    <div className="search">
      <MagnifyingGlass size={20} />
      <input className="inp" type="search" aria-label={placeholder} placeholder={placeholder} value={value} onChange={(e) => onChange(e.target.value)} />
    </div>
  )
}

export function useDebounced(value: string, ms = 300): string {
  const [v, setV] = useState(value)
  useEffect(() => { const t = setTimeout(() => setV(value), ms); return () => clearTimeout(t) }, [value, ms])
  return v
}

export function Chips<T extends string>({ options, value, onChange }: { options: [T, string][]; value: T; onChange: (v: T) => void }) {
  return (
    <div className="chips">
      {options.map(([id, label]) => (
        <button type="button" key={id} className="chip" aria-pressed={id === value} onClick={() => onChange(id)}>{label}</button>
      ))}
    </div>
  )
}

// One short message at the bottom of the screen ("Saved").
let showToast: (m: string) => void = () => undefined
export const toast = (m: string) => showToast(m)
export function Toaster() {
  const [msg, setMsg] = useState('')
  useEffect(() => { showToast = setMsg; return () => { showToast = () => undefined } }, [])
  useEffect(() => {
    if (!msg) return
    const t = setTimeout(() => setMsg(''), 3500)
    return () => clearTimeout(t)
  }, [msg])
  return msg ? <div className="toast" role="status">{msg}</div> : null
}

/** A screen that fails to draw shows this instead of a blank page. */
export class Guard extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false }
  static getDerivedStateFromError() { return { failed: true } }
  render() {
    if (!this.state.failed) return this.props.children
    return (
      <div className="auth">
        <div className="card stack">
          <h1>Something went wrong</h1>
          <p>This screen could not be shown.</p>
          <button className="btn primary" onClick={() => { this.setState({ failed: false }) }}>Try again</button>
        </div>
      </div>
    )
  }
}
