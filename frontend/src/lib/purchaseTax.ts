// Plain helpers for the purchases-and-tax screens (supplier TIN, input VAT warnings). No network.

// The same plain check the server makes (digits only, dashes and spaces are fine, 8 to 14 digits). A hint only.
export function tinHint(value: string): string {
  const raw = value.trim()
  if (!raw) return ''
  const digits = raw.replace(/[\s\-/]/g, '')
  if (!/^\d+$/.test(digits)) return 'A TIN has digits only (dashes and spaces are fine). Please check it.'
  if (digits.length < 8) return 'This TIN is too short. A TIN has at least 8 digits.'
  if (digits.length > 14) return 'This TIN is too long. A TIN has at most 14 digits.'
  return ''
}

// Reasons a person can give when VAT cannot be claimed back (same codes as the server).
export interface SupplierVat { vat_registered?: 'yes' | 'no' | 'unknown'; tax_id?: string }

export const NOT_CLAIMABLE_REASONS: { value: string; label: string }[] = [
  { value: 'private_use', label: 'Private or non-business use' },
  { value: 'entertainment', label: 'Entertainment and hospitality' },
  { value: 'motor_vehicle', label: 'Passenger motor vehicles' },
  { value: 'exempt', label: 'Exempt purchase (no VAT on this line)' },
  { value: 'no_valid_invoice', label: 'No valid VAT invoice from the supplier' },
  { value: 'no_vat', label: 'The supplier charged no VAT on this line' },
  { value: 'other', label: 'Other' },
]
export const NO_VAT_REASONS = ['exempt', 'no_vat']


// What to tell the person about the supplier's VAT status before the bill is saved.
export function supplierVatWarning(s: SupplierVat | undefined, reference: string, hasVat: boolean): string {
  if (!s || !hasVat) return ''
  if (s.vat_registered === 'no') return 'This supplier is marked as not VAT registered. VAT they show is not valid input VAT, so the whole amount is booked as cost.'
  if (s.vat_registered === 'unknown') {
    if (!(s.tax_id ?? '').trim() || !reference.trim()) return 'We do not know if this supplier is VAT registered, and the bill needs both the supplier tax ID and the supplier invoice number. Until then the VAT is booked as cost.'
    return "This supplier's VAT status is not confirmed. The VAT is counted because the bill shows their tax ID and invoice number. Check their TIN on the tax authority's website."
  }
  return ''
}
