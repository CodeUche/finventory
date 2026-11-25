/**
 * Network-level check: whatever kind of member opens the Reports home, the Reports &
 * Analytics page or the Dashboard, no request the server would refuse (403) is ever sent.
 *
 * The seam is api.get (every report request goes through it). `serverAllows` is a small
 * copy of the server rule (apps/core/permissions.py user_can_run_report) per route.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, waitFor, cleanup } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('react-hot-toast', () => ({ default: { error: vi.fn(), success: vi.fn() } }))
vi.mock('@/hooks/useDataRefresh', () => ({ useDataRefresh: () => {} }))

import AllReportsPage from '@/pages/reports/AllReportsPage'
import ReportsPage from '@/pages/reports/ReportsPage'
import DashboardPage from '@/pages/dashboard/DashboardPage'
import { api } from '@/services/api'
import { useAuthStore } from '@/store/authStore'

const PNL = {
  revenue: { gross_sales: '1200000.00', tax_collected: '0', discounts: '0' },
  cost_of_goods_sold: '700000.00', gross_profit: '500000.00', gross_margin_pct: '41.67',
  operating_expenses: '290000.00', miscellaneous_income: '0', net_profit: '210000.00', net_margin_pct: '17.50',
}

type Member = { role: string; perms: Record<string, string> }
const MEMBERS: Record<string, Member> = {
  owner: { role: 'owner', perms: {} },
  'reports-only staff': { role: 'staff', perms: { reports: 'view' } },
  'accounting member': { role: 'accountant', perms: { reports: 'view', accounting: 'view', tax: 'view', sales: 'view', bills: 'view', expenses: 'view' } },
}

/** Which module (and role / owner-only rule) each report route needs, as on the server. */
const ROUTES: { match: RegExp; module: string; accountantUp?: boolean; adminOnly?: boolean }[] = [
  { match: /^\/reports\/pnl\//, module: 'accounting', accountantUp: true },
  { match: /^\/reports\/vat-summary\//, module: 'tax', accountantUp: true },
  { match: /^\/reports\/ar-aging\//, module: 'sales' },
  { match: /^\/reports\/ap-aging\//, module: 'bills' },
  { match: /^\/reports\/expenses\//, module: 'expenses' },
  { match: /^\/reports\/inventory\//, module: 'inventory', adminOnly: true },
  { match: /^\/reports\/(sales|top-products|top-customers|cash-flow|payment-methods|catalog)\//, module: 'reports' },
]

function serverAllows(url: string, m: Member): boolean {
  const route = ROUTES.find((r) => r.match.test(url))
  if (!route) return true // not a report route (dashboard lists etc.): out of scope here
  if (m.role === 'owner' || m.role === 'admin') return true
  if (route.adminOnly) return false
  if (!['view', 'write', 'edit'].includes(m.perms[route.module] ?? 'none')) return false
  if (route.accountantUp && !['manager', 'accountant'].includes(m.role)) return false
  return true
}

describe.each(Object.entries(MEMBERS))('%s', (_name, member) => {
  let refused: string[]
  let sent: string[]
  beforeEach(() => {
    refused = []
    sent = []
    useAuthStore.setState({
      memberRole: member.role, modulePermissions: member.perms as never, planModules: null,
      user: { is_superuser: false } as never,
    })
    vi.spyOn(api, 'get').mockImplementation(async (url: string) => {
      sent.push(url)
      if (!serverAllows(url, member)) {
        refused.push(url)
        return Promise.reject({ response: { status: 403, data: {} } })
      }
      if (url.startsWith('/reports/catalog/')) return { data: { reports: [] } } as never
      if (url.startsWith('/reports/pnl/')) return { data: PNL } as never
      if (/^\/reports\/(sales|top-products|top-customers|expenses|payment-methods|customer-balance|customer-details|product-details|payments-by-customer)\//.test(url)) {
        return { data: { results: [] } } as never
      }
      // Allowed, but this test does not model the figure: a plain failure the pages already survive.
      return Promise.reject(new Error('stub: no data modelled'))
    })
  })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  const pages: [string, string, () => JSX.Element][] = [
    ['Reports home', '/reports/all', () => <AllReportsPage />],
    ['Reports & Analytics page', '/reports', () => <ReportsPage />],
    ['Dashboard', '/dashboard', () => <DashboardPage />],
  ]
  it.each(pages)('%s sends no request the server would refuse', async (_p, path, el) => {
    render(<MemoryRouter initialEntries={[path]}>{el()}</MemoryRouter>)
    await waitFor(() => expect(sent.length).toBeGreaterThan(0), { timeout: 5000 })
    await new Promise((r) => setTimeout(r, 400))
    expect(refused).toEqual([])
  })
})
