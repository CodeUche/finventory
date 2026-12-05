import { formatCurrency, formatDate } from '@/lib/utils'

export interface StatementCredit {
  opening: string
  closing: string
  current: string
  lines: { date: string; type: string; type_label: string; amount: string; balance: string; reference: string; invoice_number: string }[]
}

/** The credit a customer holds, shown apart from what they owe so nobody reads a confusing net figure. */
export default function StatementStoreCredit({ credit }: { credit?: StatementCredit | null }) {
  if (!credit) return null
  if (credit.lines.length === 0 && Number(credit.closing) === 0 && Number(credit.opening) === 0) return null
  return (
    <div className="bg-surface-800 rounded-xl p-3 space-y-2" data-testid="statement-store-credit">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-[10px] text-slate-500 uppercase tracking-wider font-semibold">Store credit (not part of the amount owed)</p>
        <p className="text-xs text-slate-400">
          Start {formatCurrency(credit.opening)} · End <span className="text-emerald-400 font-semibold">{formatCurrency(credit.closing)}</span>
        </p>
      </div>
      {credit.lines.length === 0 ? (
        <p className="text-xs text-slate-500">No store credit movement in this period.</p>
      ) : (
        <table className="w-full text-xs">
          <tbody>
            {credit.lines.map((l, i) => (
              <tr key={`${l.reference}-${i}`} className="border-t border-surface-700">
                <td className="py-1 pr-2 text-slate-400">{formatDate(l.date)}</td>
                <td className="py-1 pr-2 text-white">{l.type_label}{l.reference ? ` · ${l.reference}` : ''}</td>
                <td className={`py-1 text-right ${Number(l.amount) < 0 ? 'text-red-400' : 'text-emerald-400'}`}>{formatCurrency(l.amount)}</td>
                <td className="py-1 pl-2 text-right text-slate-300">{formatCurrency(l.balance)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}
