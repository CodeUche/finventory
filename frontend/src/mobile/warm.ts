/**
 * Loads the few lists a new sale needs (store, first products, first customers) as soon as a business is
 * open, so a sale can still be started when the signal drops later. The lists stay in memory only.
 */
import type { Customer, Warehouse } from '@/types'
import type { PhoneProduct } from '@/types/phone'
import { list } from './session'

export const PAGE_SIZE = 25

export function warmForSales(): void {
  const quiet = () => undefined
  void list<Warehouse>('/inventory/warehouses/').catch(quiet)
  void list<PhoneProduct>('/inventory/products/', { slim: '1', is_active: 'true', search: '', page: 1, page_size: PAGE_SIZE }).catch(quiet)
  void list<Customer>('/customers/', { search: '', page: 1, page_size: PAGE_SIZE }).catch(quiet)
}
