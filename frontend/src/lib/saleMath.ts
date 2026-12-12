/**
 * Sale arithmetic — mirrors the server exactly, so the total a screen shows is
 * the total the invoice is saved with.
 *
 * The server (SaleService._process_line_item + create_sale in
 * apps/sales/services.py) works line by line in Decimal, rounding each step to
 * the kobo, half-up:
 *
 *   subtotal  = round(qty × unit price)
 *   discount  = round(subtotal × discount% / 100)
 *   after     = subtotal − discount
 *   exclusive : tax = round(after × rate / 100),          line total = after + tax
 *   inclusive : tax = round(after × rate / (100 + rate)), line total = after
 *   invoice total = Σ line totals + shipping + VAT on the delivery charge
 *
 * The delivery charge is priced like the goods (`followsPrices`): the share that travels with a VAT-inclusive line
 * already contains its VAT, the share that travels with an exclusive line has VAT added. The server stores the
 * charge ex-VAT as `shipping_amount` and the charge as typed as `delivery_charge`. Invoices raised before this
 * (`delivery_follows_prices` false) keep VAT on top of every share.
 *
 * VAT on the delivery charge follows the goods (apps/sales/delivery_vat.py, ported step by step in
 * splitDelivery below): the charge is shared between the lines by value, each share carries its own
 * line's rate, rounded line by line. It applies only when the server says the rule is on (the
 * organisation's `delivery_vat_follows_goods`, read by the screen, never assumed here).
 *
 * Where a delivery charge exists: the New sale & invoice page, Edit Invoice and the online store (the store asks the
 * server for its figures, see StorefrontPage). The till (Register) and the restaurant till take NO delivery charge,
 * and quotes and recurring invoices have no field for one, so they never add delivery VAT: they call saleTotals()
 * with no shipping.
 *
 * Screens used to work in unrounded floats, or leave VAT out entirely: the New
 * Sale and Register totals had no VAT, so a cashier took the VAT-exclusive
 * amount and every taxed counter sale was saved part-paid with the VAT owed.
 */

/** Half-up to 2 places, like the server's round_money. The `e2` shift keeps
 *  binary float artefacts (1.005 × 100 = 100.4999…) from rounding the wrong way. */
export function roundMoney(n: number): number {
  if (!Number.isFinite(n) || Math.abs(n) < 1e-9) return 0
  const v = Number(n.toPrecision(15))
  const sign = v < 0 ? -1 : 1
  return sign * Number(Math.round(Number(`${Math.abs(v)}e2`)) + 'e-2')
}

export interface SaleLineInput {
  unitPrice: number
  quantity: number
  discountPercent?: number
  /** VAT rate in percent; 0 for an untaxed line. */
  taxRate?: number
  /** Price already contains the VAT (Product.tax_type === 'inclusive'). */
  inclusive?: boolean
}

export interface SaleLineAmounts {
  subtotal: number
  discount: number
  tax: number
  lineTotal: number
}

/** One line's money. `adjustment` is this line's share of a whole-invoice adjustment (see
 *  allocateAdjustment): it is added to the after-discount value BEFORE VAT, so the VAT moves with it,
 *  exactly like the server's _commit_line. With no adjustment nothing changes. */
export function saleLine(l: SaleLineInput, adjustment = 0): SaleLineAmounts {
  const rate = l.taxRate ?? 0
  const subtotal = roundMoney((l.quantity || 0) * (l.unitPrice || 0))
  const discount = roundMoney((subtotal * (l.discountPercent || 0)) / 100)
  const after = roundMoney(subtotal - discount + adjustment)
  if (l.inclusive && rate > 0) {
    return { subtotal, discount, tax: roundMoney((after * rate) / (100 + rate)), lineTotal: after }
  }
  const tax = roundMoney((after * rate) / 100)
  return { subtotal, discount, tax, lineTotal: roundMoney(after + tax) }
}

export interface SaleTotals extends SaleLineAmounts {
  /** Σ line totals + shipping — what the customer pays. */
  total: number
}

/** Half-up to the kobo for a ratio of two whole-kobo numbers, away from zero on a tie, with no float error
 *  (the server's Decimal ROUND_HALF_UP). */
function ratioKobo(numer: bigint, denom: bigint): bigint {
  const neg = (numer < 0n) !== (denom < 0n)
  const n = numer < 0n ? -numer : numer
  const d = denom < 0n ? -denom : denom
  const q = (2n * n + d) / (2n * d)
  return neg ? -q : q
}
const toKobo = (n: number): bigint => BigInt(Math.round(n * 100))

export interface AdjustmentSplit {
  /** Each line's share, in the order of the lines. Zeros when the adjustment is refused. */
  shares: number[]
  /** Why the server would refuse it, or null. */
  error: 'no-value' | 'bigger-than-invoice' | 'line-below-zero' | null
}

/**
 * Spread a signed whole-invoice adjustment over the lines in proportion to each line's after-discount value
 * (before VAT). The last line takes the rounding remainder. Same steps and refusals as the server's
 * SaleService._allocate_adjustment, so the figure on screen is the figure saved.
 */
export function allocateAdjustment(afters: number[], adjustment: number): AdjustmentSplit {
  const zeros = afters.map(() => 0)
  const adjK = toKobo(roundMoney(adjustment || 0))
  if (adjK === 0n || afters.length === 0) return { shares: zeros, error: null }
  const afterK = afters.map(toKobo)
  const baseK = afterK.reduce((a, b) => a + b, 0n)
  if (baseK <= 0n) return { shares: zeros, error: 'no-value' }
  if (adjK < 0n && -adjK > baseK) return { shares: zeros, error: 'bigger-than-invoice' }
  const sharesK: bigint[] = []
  let running = 0n
  afterK.forEach((a, i) => {
    const share = i === afterK.length - 1 ? adjK - running : ratioKobo(adjK * a, baseK)
    running += share
    sharesK.push(share)
  })
  if (sharesK.some((sh, i) => afterK[i] + sh < 0n)) return { shares: zeros, error: 'line-below-zero' }
  return { shares: sharesK.map((k) => Number(k) / 100), error: null }
}

export interface DeliverySplit {
  /** Each line's share of the delivery charge BEFORE VAT, in the order of the lines. */
  shares: number[]
  /** The VAT on each share, at that line's own rate. */
  vats: number[]
  /** Σ vats: all the VAT on the delivery. */
  vat: number
  /** The part of `vat` that is already inside the charge (VAT-inclusive lines). */
  included: number
}

/**
 * Share a delivery charge between the lines by value and charge each share the VAT of its own line.
 * Step for step the server's apps.sales.delivery_vat.split_delivery:
 *   share_i = round2(shipping × value_i / Σ value), the LAST line takes shipping − the shares before it;
 *   vat_i   = round2(share_i × rate_i / 100), line by line; for a VAT-inclusive line
 *             round2(share_i × rate_i / (100 + rate_i)), taken out of the share.
 * `basis` is each line's value after discount and its share of the adjustment (before VAT), and its rate in
 * percent. Whole kobo in BigInt: no float error, half-up like the server's Decimal ROUND_HALF_UP.
 */
export function splitDelivery(shipping: number, basis: { value: number; rate: number; inclusive?: boolean }[]): DeliverySplit {
  const zeros = basis.map(() => 0)
  const shipK = toKobo(roundMoney(shipping || 0))
  if (shipK <= 0n || basis.length === 0) return { shares: zeros, vats: zeros, vat: 0, included: 0 }
  const valueK = basis.map((b) => toKobo(b.value))
  const baseK = valueK.reduce((a, b) => a + b, 0n)
  if (baseK <= 0n) return { shares: zeros, vats: zeros, vat: 0, included: 0 }
  const shares: bigint[] = []
  const vats: bigint[] = []
  let running = 0n
  let included = 0n
  basis.forEach((b, i) => {
    const share = i === basis.length - 1 ? shipK - running : ratioKobo(shipK * valueK[i], baseK)
    running += share
    // the rate has at most two decimals (7.5 -> 750 hundredths of a percent)
    const rate = BigInt(Math.round((b.rate || 0) * 100))
    if (b.inclusive && rate > 0n) {
      const vat = ratioKobo(share * rate, 10000n + rate)
      included += vat
      shares.push(share - vat)
      vats.push(vat)
    } else {
      shares.push(share)
      vats.push(ratioKobo(share * rate, 10000n))
    }
  })
  const vatK = vats.reduce((a, b) => a + b, 0n)
  return {
    shares: shares.map((k) => Number(k) / 100), vats: vats.map((k) => Number(k) / 100),
    vat: Number(vatK) / 100, included: Number(included) / 100,
  }
}

export interface SaleBreakdown extends SaleTotals {
  /** Per line, with its share of the adjustment already in (VAT included). */
  lines: SaleLineAmounts[]
  adjustmentError: AdjustmentSplit['error']
  /** All the VAT on the delivery charge (0 when the rule is off or there is no delivery charge). Already in `total`. */
  deliveryTax: number
  /** The part of deliveryTax that is inside the charge typed (VAT-inclusive prices): not added to the total. */
  deliveryTaxIncluded: number
  /** Per line: its share of the delivery charge and the VAT on it. */
  delivery: DeliverySplit
}

/** Every figure a sale screen shows, line by line, equal to what the server saves. `adjustment` is the
 *  signed "Total adjustment"; `shipping` is the delivery charge as typed. `followsPrices` false is an invoice raised
 *  before the charge was priced like the goods (VAT on top of every share). `deliveryVat` is the server's switch
 *  (the organisation's `delivery_vat_follows_goods`): on, the charge carries the VAT of the goods it travels
 *  with; off, it carries none. The caller passes what the server told it, so the two cannot disagree. */
export function saleBreakdown(
  inputs: SaleLineInput[], shipping = 0, adjustment = 0, deliveryVat = false, followsPrices = true,
): SaleBreakdown {
  const plain = inputs.map((l) => saleLine(l))
  const split = allocateAdjustment(plain.map((a) => roundMoney(a.subtotal - a.discount)), adjustment)
  const lines = inputs.map((l, i) => saleLine(l, split.shares[i]))
  const delivery = deliveryVat
    ? splitDelivery(shipping, inputs.map((l, i) => ({
        // the line's value after discount and its adjustment share, before VAT: the server's tax basis
        value: roundMoney(plain[i].subtotal - plain[i].discount + split.shares[i]), rate: l.taxRate ?? 0,
        inclusive: followsPrices && l.inclusive,
      })))
    : splitDelivery(0, inputs.map(() => ({ value: 0, rate: 0 })))
  const sum = lines.reduce(
    (acc, l) => ({
      subtotal: acc.subtotal + l.subtotal, discount: acc.discount + l.discount,
      tax: acc.tax + l.tax, lineTotal: acc.lineTotal + l.lineTotal,
    }),
    { subtotal: 0, discount: 0, tax: 0, lineTotal: 0 },
  )
  return {
    subtotal: roundMoney(sum.subtotal),
    discount: roundMoney(sum.discount),
    tax: roundMoney(sum.tax),
    lineTotal: roundMoney(sum.lineTotal),
    total: roundMoney(sum.lineTotal + (shipping || 0) + delivery.vat - delivery.included),
    lines,
    adjustmentError: split.error,
    deliveryTax: delivery.vat,
    deliveryTaxIncluded: delivery.included,
    delivery,
  }
}

/** The totals of a sale. `adjustment` is spread over the lines BEFORE VAT (see allocateAdjustment), so VAT
 *  moves with it. */
export function saleTotals(lines: SaleLineInput[], shipping = 0, adjustment = 0, deliveryVat = false): SaleTotals {
  const { subtotal, discount, tax, lineTotal, total } = saleBreakdown(lines, shipping, adjustment, deliveryVat)
  return { subtotal, discount, tax, lineTotal, total }
}

/** The rate for a taxable product with no VAT class (server: settings.STANDARD_VAT_RATE). */
export const STANDARD_VAT_RATE = 7.5

/** What a taxable product with no VAT class is charged: 7.5 for a Nigerian business, 0 elsewhere
 *  (the server does the same). */
export const noClassRate = (country?: string | null): number => (country === 'NG' ? STANDARD_VAT_RATE : 0)

/** The VAT rate the server will apply to a product by default (SaleService.default_tax_rate):
 *  0 when the business does not charge VAT or the product is not taxable. Otherwise the rate the
 *  server sent with the product, or for a record without one, its class's rate, or 7.5 with no class. */
export function productTaxRate(
  product: { is_taxable?: boolean; tax_class?: string | null; vat_rate?: string },
  ratesByClass: Record<string, number>,
  chargesVat = true,
  noClass = STANDARD_VAT_RATE,
): number {
  if (!chargesVat || !product.is_taxable) return 0
  if (product.vat_rate != null) return parseFloat(product.vat_rate) || 0
  if (!product.tax_class) return noClass
  return ratesByClass[product.tax_class] ?? 0
}

/** The part of the VAT that is already inside the prices (VAT-inclusive lines). */
export function saleTaxIncluded(lines: SaleLineInput[]): number {
  return roundMoney(
    lines.reduce((a, l) => a + (l.inclusive && (l.taxRate ?? 0) > 0 ? saleLine(l).tax : 0), 0),
  )
}

/** How a saved invoice's delivery reads on a screen or a document: the charge as the customer pays it, the VAT
 *  added on top of it, and the VAT already inside it. `shipping_amount` is ex-VAT in the books. */
export function deliveryFigures(inv: {
  shipping_amount?: string | number | null
  shipping_tax_amount?: string | number | null
  delivery_vat_included?: string | number | null
}): { charge: number; vatOnTop: number; vatIncluded: number } {
  const net = Number(inv.shipping_amount ?? 0) || 0
  const vat = Number(inv.shipping_tax_amount ?? 0) || 0
  const inside = Number(inv.delivery_vat_included ?? 0) || 0
  return { charge: roundMoney(net + inside), vatOnTop: roundMoney(vat - inside), vatIncluded: inside }
}
