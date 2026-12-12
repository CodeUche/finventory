import { useCallback, useEffect, useState } from 'react'
import { taxApi } from '@/services/api'
import { noClassRate, productTaxRate } from '@/lib/saleMath'
import { useAuthStore } from '@/store/authStore'

/** The VAT rate to show for a product on the till screens, matching the server
 *  (SaleService.default_tax_rate), including 0 when the business does not charge VAT. */
export function useProductTaxRate(): (product: Parameters<typeof productTaxRate>[0]) => number {
  const chargesVat = useAuthStore((s) => s.organisation?.charges_vat) !== false
  const country = useAuthStore((s) => s.organisation?.country)
  const [rates, setRates] = useState<Record<string, number>>({})
  useEffect(() => {
    if (!chargesVat) return
    taxApi.classes({ silentErrors: true }).then(({ data }) => {
      const list: { id: string; rate: string }[] = data.results ?? data
      setRates(Object.fromEntries(list.map((c) => [c.id, parseFloat(c.rate) || 0])))
    }).catch(() => {})
  }, [chargesVat])
  return useCallback((product) => productTaxRate(product, rates, chargesVat, noClassRate(country)), [rates, chargesVat, country])
}
