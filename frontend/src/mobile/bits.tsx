/** Small pieces shared by the list and detail screens. */
import { useCallback, useEffect, useState, type ReactNode } from 'react'
import type { Invoice } from '@/types'
import { list } from './session'
import { errorText, Busy } from './ui'
import { initials } from './format'

const STATUS: Record<Invoice['status'], [string, string]> = {
  draft: ['Draft', 'n'],
  proforma: ['Proforma', 'b'],
  confirmed: ['Unpaid', 'y'],
  paid: ['Paid', 'g'],
  partially_paid: ['Part paid', 'y'],
  overdue: ['Overdue', 'r'],
  voided: ['Cancelled', 'n'],
  credit: ['On credit', 'b'],
  returned: ['Returned', 'n'],
}

export function StatusPill({ status }: { status: Invoice['status'] }) {
  const [label, tone] = STATUS[status] ?? [status, 'n']
  return <span className={`pill ${tone}`}>{label}</span>
}

export function Row(props: { title: string; detail?: ReactNode; end?: ReactNode; avatar?: string; onClick?: () => void }) {
  const inner = (
    <>
      {props.avatar !== undefined && <span className="ini">{initials(props.avatar)}</span>}
      <span className="mid">
        <span className="t" style={{ display: 'block' }}>{props.title}</span>
        {props.detail && <span className="d" style={{ display: 'block' }}>{props.detail}</span>}
      </span>
      {props.end && <span className="end">{props.end}</span>}
    </>
  )
  return props.onClick
    ? <button type="button" className="row" onClick={props.onClick}>{inner}</button>
    : <div className="row">{inner}</div>
}

export function KV({ label, value, total }: { label: string; value: ReactNode; total?: boolean }) {
  return (
    <div className={total ? 'kv total' : 'kv'}>
      <span className="l">{label}</span>
      <span className="r amt">{value}</span>
    </div>
  )
}

const PAGE_SIZE = 25

/** A server list shown a page at a time. Changing `params` starts again from the first page. */
export function usePaged<T>(path: string, params: Record<string, string | undefined>) {
  const key = `${path} ${JSON.stringify(params)}`
  const [state, setState] = useState<{ key: string; items: T[]; count: number; page: number; error: string; busy: boolean }>(
    { key, items: [], count: 0, page: 1, error: '', busy: true })
  const [want, setWant] = useState({ key, page: 1, turn: 0 })
  const page = want.key === key ? want.page : 1
  useEffect(() => {
    let live = true
    setState((s) => ({ ...s, key, items: s.key === key ? s.items : [], busy: true, error: '' }))
    list<T>(path, { ...params, page, page_size: PAGE_SIZE }).then(
      (res) => {
        if (live) setState((s) => ({ key, items: page === 1 ? res.results : [...s.items, ...res.results], count: res.count, page, error: '', busy: false }))
      },
      (e: unknown) => { if (live) setState((s) => ({ ...s, key, error: errorText(e), busy: false })) },
    )
    return () => { live = false }
    // `key` stands for path and params.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, page, want.turn])
  const more = useCallback(() => setWant({ key, page: state.page + 1, turn: 0 }), [key, state.page])
  const retry = useCallback(() => setWant((w) => ({ key, page, turn: w.turn + 1 })), [key, page])
  return { ...state, hasMore: state.items.length < state.count, more, retry }
}

export function PagedList<T>({ paged, empty, row }: { paged: ReturnType<typeof usePaged<T>>; empty: string; row: (item: T) => ReactNode }) {
  return (
    <>
      {paged.items.length > 0 && <div className="card">{paged.items.map(row)}</div>}
      {paged.error && (
        <>
          <div className="err" role="alert">{paged.error}</div>
          <button className="btn outline" onClick={paged.retry}>Try again</button>
        </>
      )}
      {paged.busy && <Busy />}
      {!paged.busy && !paged.error && paged.items.length === 0 && <div className="empty">{empty}</div>}
      {!paged.busy && paged.hasMore && <button className="btn outline" onClick={paged.more}>Show more</button>}
    </>
  )
}
