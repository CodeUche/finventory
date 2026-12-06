/** The server refuses input VAT that is more than the standard rate allows, unless the person says why. */

/** True when an error message is that refusal ("The VAT on a line (x) is more than the standard rate allows (y)..."). */
export const isVatExcessRefusal = (message: string) => /more than the standard rate/i.test(message)

/** The server wants at least 5 characters. */
export const VAT_EXCESS_MIN = 5

export const vatExcessReasonOk = (reason: string) => reason.trim().length >= VAT_EXCESS_MIN

export default function VatExcessReasonField({
  value, onChange, id, className = '',
}: {
  value: string
  onChange: (v: string) => void
  id?: string
  className?: string
}) {
  const short = value.trim().length > 0 && !vatExcessReasonOk(value)
  return (
    <div className={className} data-testid="vat-excess-reason">
      <label className="text-[11px] block" htmlFor={id} style={{ color: 'var(--ds-warn)' }}>
        Why is the VAT higher than the standard rate?
      </label>
      <input
        id={id} className="input py-1 text-xs w-full" maxLength={200} value={value}
        placeholder="For example: supplier charged an extra levy"
        aria-invalid={short || undefined}
        onChange={(e) => onChange(e.target.value)}
      />
      {short && <p className="text-[11px] mt-0.5" style={{ color: 'var(--ds-bad)' }}>Write at least {VAT_EXCESS_MIN} characters.</p>}
    </div>
  )
}
