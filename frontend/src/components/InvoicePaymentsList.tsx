/**
 * The payments taken on an invoice, with what really arrived.
 *
 * `amount` is what was settled against the invoice. When the customer withheld tax, the
 * cash that arrived is smaller; both are shown so the till, the bank and the invoice can
 * each be matched. A cheque shows whether it is still waiting to be banked.
 */
import { formatCurrency } from '@/lib/utils'
import type { SalePayment } from '@/types'

const CHEQUE_LABEL: Record<string, string> = {
  undeposited: 'Cheque not banked yet',
  deposited: 'Cheque banked',
  bounced: 'Cheque bounced',
}

export default function InvoicePaymentsList({ payments }: { payments?: SalePayment[] }) {
  const rows = (payments ?? []).filter((p) => Number(p.amount) > 0)
  if (rows.length === 0) return null
  return (
    <div>
      <p className="text-xs uppercase tracking-wider mb-2" style={{ color: 'var(--ds-muted)' }}>Payments received</p>
      <ul className="space-y-1.5">
        {rows.map((p) => {
          const wht = Number(p.wht_amount ?? 0)
          return (
            <li key={p.id} className="text-sm flex flex-wrap justify-between gap-x-3" style={{ color: 'var(--ds-title)' }}>
              <span className="capitalize">
                {p.method.replace('_', ' ')}
                {p.cheque_number ? ` ${p.cheque_number}` : ''}
                {p.cheque_status && CHEQUE_LABEL[p.cheque_status] ? ` · ${CHEQUE_LABEL[p.cheque_status]}` : ''}
              </span>
              <span>
                {formatCurrency(p.amount)}
                {wht > 0 && (
                  <span className="text-xs ml-2" style={{ color: 'var(--ds-muted)' }}>
                    ({formatCurrency(p.cash_received ?? '0')} received + {formatCurrency(p.wht_amount ?? '0')} tax withheld)
                  </span>
                )}
              </span>
            </li>
          )
        })}
      </ul>
    </div>
  )
}
