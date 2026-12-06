/**
 * Offline cache warm — proactively loads every CRUD entity collection the
 * user can read, so the app is fully usable offline even for screens the
 * user hasn't visited yet this session.
 *
 * Product requirement: traders in local markets have highly unstable
 * internet. Login is online, but everything after must work offline with
 * full CRUD, syncing when connectivity returns. Without this warm, only
 * pages the user happened to open while online would be available offline.
 *
 * How it works
 * ────────────
 * Every request goes through the normal `api` client, so the response
 * interceptor writes it into offlineCache (exact URL) AND seeds localStore
 * (per-entity records) automatically — nothing here touches the caches
 * directly. The fresh-cache gate makes re-warms cheap: anything fetched in
 * the last 5 minutes is served from IndexedDB without a network hit.
 *
 * Rules:
 *   • Priority order — the selling path first (invoices, products, stock,
 *     customers …), bookkeeping modules after.
 *   • Permission-aware — modules the user can't view (module permissions)
 *     or that the plan excludes are skipped entirely: no 403/402 spam.
 *   • Staggered — a 3-lane worker pool so the warm never competes with the
 *     user's own actions for bandwidth.
 *   • Full pagination for products, customers, and sales invoices (traders
 *     need complete catalogs offline); first page only for the rest.
 *   • Silent — failures are swallowed; no spinners, no toasts.
 *   • Aborts when the device goes offline mid-warm; an aborted warm is NOT
 *     marked complete, so the next trigger (reconnect) resumes it.
 */

import {
  salesApi, inventoryApi, customerApi, quoteApi, creditApi, locationApi,
  recurringApi, invoiceFolderApi, purchaseApi, billApi, supplierApi,
  expenseApi, budgetApi, accountingApi, payrollApi, taxApi, whtApi,
  exciseApi, orgApi, teamApi,
} from '@/services/api'
import { useAuthStore } from '@/store/authStore'
import type { ModuleKey } from '@/types'

const CONCURRENCY = 3
// Safety cap on pagination: 60 pages × 25/page = 1 500 records per entity.
const MAX_PAGES = 60

interface WarmSignal { aborted: boolean }

interface WarmTask {
  /** Module gate — null means "always needed" (org/team basics). */
  module: ModuleKey | null
  /** The server only answers an owner or admin (a manager or accountant would get a 403), so only they ask. */
  adminOnly?: boolean
  run: (signal: WarmSignal) => Promise<void>
}

// ── Permission / plan gating ─────────────────────────────────────────────────
// Mirrors useModuleAccess (owner/admin/superuser bypass module permissions)
// and the Sidebar's plan gate (planModules applies to everyone but superusers).
function canWarmTask(task: WarmTask): boolean {
  const s = useAuthStore.getState()
  if (task.adminOnly && !s.user?.is_superuser && s.memberRole !== 'owner' && s.memberRole !== 'admin') return false
  return canWarmModule(task.module)
}

function canWarmModule(module: ModuleKey | null): boolean {
  const s = useAuthStore.getState()
  if (module === null) return true
  if (s.user?.is_superuser) return true
  if (s.planModules !== null && !s.planModules.includes(module)) return false
  if (s.memberRole === 'owner' || s.memberRole === 'admin') return true
  return (s.modulePermissions[module] ?? 'none') !== 'none'
}

// ── Pagination helper ────────────────────────────────────────────────────────
// First request carries NO page param — that's the exact URL module pages
// request on mount, so the offline cache key matches. Subsequent pages follow
// DRF's `next` link via ?page=N.
async function fetchAllPages(
  fetchPage: (params?: object) => Promise<{ data: unknown }>,
  signal: WarmSignal,
): Promise<void> {
  const first = await fetchPage()
  let next = (first.data as { next?: string | null } | null)?.next
  let page = 2
  while (next && page <= MAX_PAGES && !signal.aborted && navigator.onLine) {
    const resp = await fetchPage({ page })
    next = (resp.data as { next?: string | null } | null)?.next
    page++
  }
}

// Every background load is quiet: a member who may not read something must see neither
// an error toast nor an uncaught error because of a warm-up they never asked for.
const SILENT = { silentErrors: true } as const

// ── Warm plan (priority order: the selling path first) ───────────────────────
function buildWarmPlan(): WarmTask[] {
  const one = (module: ModuleKey | null, call: () => Promise<unknown>, adminOnly = false): WarmTask =>
    ({ module, adminOnly, run: async () => { await call() } })
  const paged = (module: ModuleKey | null, call: (params?: object) => Promise<{ data: unknown }>): WarmTask =>
    ({ module, run: (signal) => fetchAllPages(call, signal) })

  return [
    // ── Selling path — what a trader needs at the stall ──
    paged('sales', (p) => salesApi.invoices(p, SILENT)),
    paged('inventory', (p) => inventoryApi.products(p, SILENT)),
    one('inventory', () => inventoryApi.stock(undefined, SILENT)),
    one('inventory', () => inventoryApi.warehouses(SILENT)),
    one('inventory', () => inventoryApi.batches(undefined, SILENT)),
    one('inventory', () => inventoryApi.categories(SILENT)),
    paged('customers', (p) => customerApi.list(p, SILENT)),
    one('quotes', () => quoteApi.list(undefined, SILENT)),
    // Background warm: a member who may not read these must not see an error toast.
    one('sales', () => creditApi.list(undefined, SILENT)),
    one('sales', () => locationApi.list(undefined, SILENT), true),
    // ── The rest — bookkeeping and administration ──
    one('recurring', () => recurringApi.list(SILENT)),
    one('sales', () => invoiceFolderApi.list(undefined, SILENT)),
    one('purchases', () => purchaseApi.list(undefined, SILENT)),
    one('bills', () => billApi.list(undefined, SILENT)),
    one('bills', () => billApi.folders(undefined, SILENT)),
    one('suppliers', () => supplierApi.list(undefined, SILENT)),
    one('expenses', () => expenseApi.list(undefined, SILENT)),
    one('expenses', () => expenseApi.categories(SILENT)),
    one('expenses', () => expenseApi.groups(undefined, SILENT)),
    one('budget', () => budgetApi.list(SILENT)),
    one('budget', () => budgetApi.monitoring(undefined, SILENT)),
    one('accounting', () => accountingApi.accounts(undefined, SILENT)),
    one('accounting', () => accountingApi.journal(undefined, SILENT)),
    one('accounting', () => accountingApi.assets(SILENT)),
    one('payroll', () => payrollApi.employees(undefined, SILENT)),
    one('payroll', () => payrollApi.runs(undefined, SILENT)),
    one('tax', () => taxApi.classes(SILENT)),
    one('tax', () => taxApi.configs(SILENT), true),
    one('tax', () => taxApi.obligations(undefined, SILENT)),
    one('tax', () => taxApi.vatTransactions(undefined, SILENT)),
    one('tax', () => whtApi.rates(SILENT)),
    one('tax', () => whtApi.transactions(undefined, SILENT)),
    one('tax', () => exciseApi.list(SILENT)),
    one('team', () => teamApi.members(SILENT)),
    one(null, () => orgApi.list(SILENT)),
  ]
}

// ── Runner ───────────────────────────────────────────────────────────────────

let _warming = false
// Orgs fully warmed this app session — aborted warms are NOT recorded, so a
// reconnect re-triggers and resumes (fresh-cache gate skips completed URLs).
const _warmedOrgs = new Set<string>()
const warmKey = (userId: string | undefined, orgId: string) => `${userId ?? 'nouser'}|${orgId}`

// Sign-out wipes the saved copies, so a finished warm no longer counts: forget
// everything when the user signs out or a different user signs in.
useAuthStore.subscribe((state, prev) => {
  if ((prev.user?.id ?? null) !== (state.user?.id ?? null) || (prev.isAuthenticated && !state.isAuthenticated)) {
    _warmedOrgs.clear()
  }
})

/** Test hook — resets module state between test cases. */
export function __resetWarmStateForTests(): void {
  _warming = false
  _warmedOrgs.clear()
}

export async function warmOfflineCache(orgId: string): Promise<void> {
  const s = useAuthStore.getState()
  const doneKey = warmKey(s.user?.id, orgId)
  if (_warming || _warmedOrgs.has(doneKey)) return
  if (!navigator.onLine) return
  // Real-token sessions only: an offline grace session can't reach the
  // network, and warming through the cache adapter would be a no-op anyway.
  if (!s.isAuthenticated || !s.tokens?.access || s.isOfflineSession) return

  _warming = true
  const signal: WarmSignal = { aborted: false }
  const onOffline = () => { signal.aborted = true }
  window.addEventListener('offline', onOffline)
  // Stop the moment the person who started this warm is no longer signed in to
  // this business (sign-out, or a different user). Checked before every step.
  const startUser = s.user?.id
  const stillSameSession = () => {
    const st = useAuthStore.getState()
    return st.isAuthenticated && st.user?.id === startUser && st.organisation?.id === orgId
  }
  const unsubscribe = useAuthStore.subscribe(() => { if (!stillSameSession()) signal.aborted = true })

  try {
    const queue = buildWarmPlan().filter(canWarmTask)
    const worker = async () => {
      while (queue.length > 0 && !signal.aborted && navigator.onLine && stillSameSession()) {
        const task = queue.shift()!
        try {
          await task.run(signal)
        } catch { /* silent — a failed warm just means that screen loads on demand */ }
      }
    }
    await Promise.all(Array.from({ length: CONCURRENCY }, () => worker()))
    if (!signal.aborted) _warmedOrgs.add(doneKey)
  } finally {
    window.removeEventListener('offline', onOffline)
    unsubscribe()
    _warming = false
  }
}
