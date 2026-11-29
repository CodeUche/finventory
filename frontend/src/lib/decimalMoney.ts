/**
 * Exact money sums on decimal strings (no floating point).
 *
 * The API sends amounts as decimal strings ("2150.0000"). Adding them as JavaScript numbers can
 * drift by a kobo, so anything the screen adds or subtracts is done in whole kobo (BigInt) and
 * turned back into a string. Used by the cheque deposit and card settlement screens.
 */

/** "2,150.50" -> 215050n kobo. Anything that is not a plain amount becomes 0n. Rounds half up past 2 places. */
export function toKobo(value: string | number | null | undefined): bigint {
  const raw = String(value ?? '').replace(/,/g, '').trim()
  const m = /^(-)?(\d*)(?:\.(\d*))?$/.exec(raw)
  if (!m || (m[2] === '' && (m[3] ?? '') === '')) return 0n
  const whole = BigInt(m[2] || '0')
  const frac = (m[3] ?? '').padEnd(3, '0')
  let kobo = whole * 100n + BigInt(frac.slice(0, 2))
  if (Number(frac[2]) >= 5) kobo += 1n
  return m[1] ? -kobo : kobo
}

/** 215050n -> "2150.50" */
export function fromKobo(kobo: bigint): string {
  const neg = kobo < 0n
  const abs = neg ? -kobo : kobo
  const whole = abs / 100n
  const frac = (abs % 100n).toString().padStart(2, '0')
  return `${neg ? '-' : ''}${whole}.${frac}`
}

export function sumAmounts(values: Array<string | number | null | undefined>): string {
  return fromKobo(values.reduce<bigint>((acc, v) => acc + toKobo(v), 0n))
}

/** a - b as a decimal string. */
export function subtractAmounts(a: string, b: string): string {
  return fromKobo(toKobo(a) - toKobo(b))
}
