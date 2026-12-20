/**
 * What a sale comes to, worked out in whole kobo with BigInt (no floating point), line by line and
 * rounded half up like the server (see lib/saleMath.ts for the web version of the same rules).
 * The server works out the real figures when the sale is saved; this is what the cashier is shown
 * and the amount taken as paid.
 */
const ZERO = BigInt(0)
const TWO = BigInt(2)
const TEN = BigInt(10)

/** "12.5" -> units of 1/10^places. Anything that is not a plain number becomes 0. */
export function scaled(value: string | number | null | undefined, places: number): bigint {
  const m = /^(\d*)(?:\.(\d*))?$/.exec(String(value ?? '').replace(/,/g, '').trim())
  if (!m || (m[1] === '' && !m[2])) return ZERO
  const frac = ((m[2] ?? '') + '0'.repeat(places)).slice(0, places)
  return BigInt(m[1] || '0') * TEN ** BigInt(places) + BigInt(frac || '0')
}

function ratio(numer: bigint, denom: bigint): bigint {
  return (TWO * numer + denom) / (TWO * denom)
}

export interface Line {
  /** Quantity as typed, up to 2 decimal places. */
  quantity: string
  /** Unit price as the server sent it. */
  unitPrice: string
  /** VAT percent, "0" when none. */
  vatRate: string
  inclusive: boolean
}

/** Kobo for one line: price x quantity, then VAT on top unless the price already holds it. */
export function lineKobo(l: Line): bigint {
  const after = ratio(scaled(l.quantity, 2) * scaled(l.unitPrice, 4), TEN ** BigInt(4))
  const rate = scaled(l.vatRate, 2)
  if (rate === ZERO || l.inclusive) return after
  return after + ratio(after * rate, BigInt(10000))
}

export function totalKobo(lines: Line[]): bigint {
  return lines.reduce((sum, l) => sum + lineKobo(l), ZERO)
}

/** 215050n -> "2150.50" */
export function koboText(kobo: bigint): string {
  const whole = kobo / BigInt(100)
  return `${whole}.${(kobo % BigInt(100)).toString().padStart(2, '0')}`
}

/** null when the quantity is fine, otherwise the words to show. */
export function quantityProblem(quantity: string): string | null {
  const q = quantity.trim()
  if (!/^\d+(\.\d*)?$/.test(q)) return 'Type a quantity as a number, for example 2 or 1.5.'
  if (/\.\d{3,}/.test(q)) return 'A quantity can have at most 2 decimal places, for example 1.25.'
  if (scaled(q, 2) <= BigInt(0)) return 'Each quantity must be more than zero.'
  if (scaled(q, 2) > BigInt(1000000)) return 'A quantity cannot be more than 10,000.'
  return null
}


/** Add (or take away) whole units from a typed quantity, in whole hundredths, with no floating point. */
export function bumpQuantity(quantity: string, by: number): string {
  const next = scaled(quantity, 2) + BigInt(by * 100)
  const whole = next / BigInt(100)
  const hundredths = (next % BigInt(100)).toString().padStart(2, '0').replace(/0+$/, '')
  return hundredths ? `${whole}.${hundredths}` : `${whole}`
}

/**
 * What a sale can come to when the product's tax type is unknown: the lowest figure (price already holds the VAT)
 * and the highest (VAT added on top). The server decides which one is right when the sale is saved.
 */
export function totalRangeKobo(lines: Array<Line & { taxUnknown: boolean }>): { low: bigint; high: bigint } {
  const as = (inclusiveForUnknown: boolean) =>
    totalKobo(lines.map((l) => (l.taxUnknown ? { ...l, inclusive: inclusiveForUnknown } : l)))
  return { low: as(true), high: as(false) }
}

/** The amount before VAT, from the server's figures: total less VAT (an inclusive price makes "subtotal" a gross figure). */
export function netKobo(total: string, tax: string): bigint {
  return scaled(total, 2) - scaled(tax, 2)
}
