import { Menu, Search, X, Package, Receipt, Users, Sun, Moon, RefreshCw, ChevronDown } from 'lucide-react'
import { format } from 'date-fns'
import { useState, useEffect, useRef, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import toast from 'react-hot-toast'
import { useAuthStore } from '@/store/authStore'
import { useModuleAccess } from '@/hooks/useModuleAccess'
import { orgApi, inventoryApi, salesApi, customerApi, bypassNextGets } from '@/services/api'
import { setActiveCurrency, formatCurrency, SUPPORTED_CURRENCIES, apiErrorMessage } from '@/lib/utils'
import NotificationBell from '@/components/NotificationBell'
import MessagesBell from '@/components/MessagesBell'
import { SyncStatusBadge } from '@/components/SyncStatusBadge'
import { getStoredTheme, setTheme, type Theme } from '@/hooks/useTheme'
import BrandLogo from '@/components/BrandLogo'
import { offlineCache } from '@/lib/offlineCache'
import '@/styles/app-shell.css'

const CURRENCIES = SUPPORTED_CURRENCIES

interface SearchResult {
  type: 'product' | 'invoice' | 'customer'
  id: string
  primary: string
  secondary: string
  href: string
}

interface TopBarProps {
  onMenuClick: () => void
}

export default function TopBar({ onMenuClick }: TopBarProps) {
  const { organisation, updateOrganisation, user } = useAuthStore()
  const { canWrite: canChangeSettings } = useModuleAccess('settings')
  const navigate = useNavigate()
  const [currentTheme, setCurrentTheme] = useState<Theme>(getStoredTheme)

  const toggleTheme = () => {
    const next: Theme = currentTheme === 'dark' ? 'light' : 'dark'
    setTheme(next)
    setCurrentTheme(next)
  }

  const [query, setQuery] = useState('')
  const [results, setResults] = useState<SearchResult[]>([])
  const [searching, setSearching] = useState(false)
  const [showDrop, setShowDrop] = useState(false)
  const [activeIndex, setActiveIndex] = useState(-1)
  const [refreshing, setRefreshing] = useState(false)
  const inputRef = useRef<HTMLInputElement>(null)
  const dropRef = useRef<HTMLDivElement>(null)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  /**
   * Global refresh, usable from anywhere in the app.
   * Bypasses the GET cache for the next requests, then broadcasts
   * `audity:data-changed` — the event every page's useDataRefresh() subscribes
   * to — so the current module reloads its own data without a full page reload.
   */
  const handleGlobalRefresh = () => {
    if (refreshing) return
    setRefreshing(true)
    try {
      bypassNextGets(8000)
      // Same clean-up the dashboard's own refresh used to do: drop cached reports,
      // membership and plan responses, and ask AppLayout to re-load them.
      void Promise.allSettled([
        offlineCache.invalidatePrefix('/reports/'),
        offlineCache.invalidatePrefix('/tenancy/organisations/my_membership/'),
        offlineCache.invalidatePrefix('/tenancy/memberships/'),
        offlineCache.invalidatePrefix('/tenancy/organisations/'),
        offlineCache.invalidatePrefix('/subscriptions/current/'),
      ]).then(() => {
        window.dispatchEvent(new CustomEvent('audity:app-refresh'))
        window.dispatchEvent(new CustomEvent('audity:data-changed'))
      })
    } finally {
      // Spin briefly so the action always reads as "something happened",
      // even when the page's own fetch resolves instantly from cache.
      setTimeout(() => setRefreshing(false), 600)
    }
  }

  const handleCurrencyChange = async (newCurrency: string) => {
    if (!organisation || newCurrency === organisation.currency) return
    try {
      // This handler shows the failure itself, so the global handler stays quiet: otherwise a viewer saw the refusal twice.
      await orgApi.update(organisation.id, { currency: newCurrency }, { silentErrors: true })
      updateOrganisation({ currency: newCurrency })
      setActiveCurrency(newCurrency)
      toast.success(`Currency changed to ${newCurrency}`)
    } catch (err: unknown) {
      toast.error(apiErrorMessage(err, 'Failed to update currency'), { id: 'currency-change-failed' })
    }
  }

  const runSearch = useCallback(async (q: string) => {
    if (!q.trim()) { setResults([]); return }
    setSearching(true)
    try {
      const [prodRes, invRes, custRes] = await Promise.allSettled([
        inventoryApi.products({ search: q, page_size: 5 }),
        salesApi.invoices({ search: q, page_size: 5 }),
        customerApi.list({ search: q, page_size: 5 }),
      ])

      const out: SearchResult[] = []

      if (prodRes.status === 'fulfilled') {
        const items = prodRes.value.data.results ?? prodRes.value.data
        items.slice(0, 4).forEach((p: any) => out.push({
          type: 'product',
          id: p.id,
          primary: p.name,
          secondary: `SKU: ${p.sku}`,
          href: '/inventory/products',
        }))
      }

      if (invRes.status === 'fulfilled') {
        const items = invRes.value.data.results ?? invRes.value.data
        items.slice(0, 4).forEach((inv: any) => out.push({
          type: 'invoice',
          id: inv.id,
          primary: inv.invoice_number,
          secondary: `${inv.customer_name ?? 'Walk-in'} · ${formatCurrency(inv.total_amount)}`,
          href: '/sales',
        }))
      }

      if (custRes.status === 'fulfilled') {
        const items = custRes.value.data.results ?? custRes.value.data
        items.slice(0, 4).forEach((c: any) => out.push({
          type: 'customer',
          id: c.id,
          primary: c.name,
          secondary: c.email ?? c.phone ?? '',
          href: '/customers',
        }))
      }

      setResults(out)
      setActiveIndex(-1)
      setShowDrop(true)
    } catch {
      // silently fail
    } finally {
      setSearching(false)
    }
  }, [])

  useEffect(() => {
    if (timerRef.current) clearTimeout(timerRef.current)
    if (!query.trim()) {
      setResults([])
      setShowDrop(false)
      return
    }
    timerRef.current = setTimeout(() => runSearch(query), 350)
    return () => { if (timerRef.current) clearTimeout(timerRef.current) }
  }, [query, runSearch])

  // Close on outside click
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (
        dropRef.current && !dropRef.current.contains(e.target as Node) &&
        inputRef.current && !inputRef.current.contains(e.target as Node)
      ) {
        setShowDrop(false)
      }
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [])

  const handleSelect = (r: SearchResult) => {
    setQuery('')
    setShowDrop(false)
    setActiveIndex(-1)
    navigate(r.href)
  }

  const clearSearch = () => {
    setQuery('')
    setResults([])
    setShowDrop(false)
    setActiveIndex(-1)
    inputRef.current?.focus()
  }

  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (!showDrop || results.length === 0) return
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setActiveIndex((prev) => Math.min(prev + 1, results.length - 1))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setActiveIndex((prev) => Math.max(prev - 1, 0))
    } else if (e.key === 'Enter' && activeIndex >= 0) {
      e.preventDefault()
      handleSelect(results[activeIndex])
    } else if (e.key === 'Escape') {
      setShowDrop(false)
      setActiveIndex(-1)
    }
  }

  const iconFor = (type: SearchResult['type']) => {
    if (type === 'product') return <Package size={13} className="text-brand-400" />
    if (type === 'invoice') return <Receipt size={13} className="text-emerald-400" />
    return <Users size={13} className="text-purple-400" />
  }

  const labelFor = (type: SearchResult['type']) => {
    if (type === 'product') return 'Product'
    if (type === 'invoice') return 'Invoice'
    return 'Customer'
  }

  /** Splits `text` at every occurrence of `q` and wraps matches in a highlight span. */
  const highlight = (text: string, q: string) => {
    if (!q.trim()) return <span>{text}</span>
    const escaped = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    const parts = text.split(new RegExp(`(${escaped})`, 'gi'))
    const lower = q.toLowerCase()
    return (
      <>
        {parts.map((part, i) =>
          part.toLowerCase() === lower ? (
            <mark key={i} className="bg-brand-500/30 text-brand-300 rounded px-0.5 not-italic font-semibold">
              {part}
            </mark>
          ) : (
            <span key={i}>{part}</span>
          )
        )}
      </>
    )
  }

  const initials = `${user?.first_name?.[0] ?? ''}${user?.last_name?.[0] ?? ''}`.toUpperCase() || (user?.email?.[0]?.toUpperCase() ?? '?')

  return (
    /* relative z-40: the TopBar must sit ABOVE page content so its dropdowns
       (notifications, search) fully cover page elements and their click-away
       overlays actually receive outside clicks. Modals (z-50) still win. */
    <header className="sh-top">
      <div className="sh-top-logo">
        <button onClick={onMenuClick} aria-label="Open menu" className="sh-icon-btn sh-menu">
          <Menu size={22} />
        </button>
        <BrandLogo />
      </div>

      {/* Search bar */}
      <div className="sh-search">
        <Search size={19} className="sh-search-ico" />
        <input
          ref={inputRef}
          type="text"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onFocus={() => { if (results.length > 0) setShowDrop(true) }}
          onKeyDown={handleKeyDown}
          placeholder="Search products, invoices, customers..."
          aria-label="Search products, invoices, customers"
        />
        {query && (
          <button onClick={clearSearch} className="sh-search-clear" aria-label="Clear search">
            <X size={15} />
          </button>
        )}

        {/* Search dropdown */}
        {showDrop && (
          <div ref={dropRef} className="absolute top-full left-0 right-0 mt-2 bg-surface-800 border border-surface-700 rounded-xl shadow-2xl z-50 overflow-hidden">
            {searching ? (
              <div className="px-4 py-3 text-xs text-slate-500">Searching…</div>
            ) : results.length === 0 ? (
              <div className="px-4 py-3 text-xs text-slate-500">No results for "{query}"</div>
            ) : (
              <ul>
                {results.map((r, idx) => {
                  const isActive = idx === activeIndex
                  return (
                    <li key={`${r.type}-${r.id}`}>
                      <button
                        onClick={() => handleSelect(r)}
                        onMouseEnter={() => setActiveIndex(idx)}
                        className={[
                          'w-full flex items-center gap-3 px-4 py-2.5 transition-colors text-left',
                          isActive ? 'bg-brand-500/15 border-l-2 border-brand-500' : 'hover:bg-surface-700/60 border-l-2 border-transparent',
                        ].join(' ')}
                      >
                        <div className={[
                          'w-6 h-6 rounded-md flex items-center justify-center shrink-0 transition-colors',
                          isActive ? 'bg-brand-500/20' : 'bg-surface-700',
                        ].join(' ')}>
                          {iconFor(r.type)}
                        </div>
                        <div className="flex-1 min-w-0">
                          <p className="text-sm text-white truncate">{highlight(r.primary, query)}</p>
                          <p className="text-xs text-slate-500 truncate">{highlight(r.secondary, query)}</p>
                        </div>
                        <span className={[
                          'text-[10px] font-medium uppercase tracking-wider shrink-0',
                          isActive ? 'text-brand-400' : 'text-slate-600',
                        ].join(' ')}>
                          {labelFor(r.type)}
                        </span>
                      </button>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        )}
      </div>

      <div className="sh-date">{format(new Date(), 'EEEE, MMMM do yyyy')}.</div>

      <div className="sh-actions">
        {/* Global refresh — works on every page: bypasses the GET cache, then
            fires audity:data-changed, which every module's useDataRefresh
            listens for and re-runs its own load(). */}
        <button
          onClick={handleGlobalRefresh}
          disabled={refreshing}
          className="sh-icon-btn sh-refresh"
          aria-label="Refresh data"
          title="Refresh this page's data"
        >
          <RefreshCw size={20} className={refreshing ? 'animate-spin' : ''} />
        </button>

        {/* Theme toggle */}
        <button
          onClick={toggleTheme}
          className="sh-icon-btn"
          aria-label="Toggle theme"
          title={currentTheme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
        >
          {currentTheme === 'dark' ? <Sun size={20} /> : <Moon size={20} />}
        </button>

        {/* Offline sync queue status (hidden when the queue is empty) */}
        <SyncStatusBadge />

        {/* In-app messaging (Track B) — unread badge + quick-reply panel */}
        <MessagesBell />

        {/* Real-time notifications bell */}
        <NotificationBell />

        {/* Currency selector */}
        {organisation && canChangeSettings && (
          <label className="sh-currency">
            <span>Currency</span>
            <select
              value={organisation.currency}
              onChange={(e) => handleCurrencyChange(e.target.value)}
              aria-label="Currency"
            >
              {CURRENCIES.map((c) => (
                <option key={c} value={c}>{c}</option>
              ))}
              {/* Keep current currency selectable even if not in list */}
              {!CURRENCIES.includes(organisation.currency) && (
                <option value={organisation.currency}>{organisation.currency}</option>
              )}
            </select>
            <ChevronDown size={16} aria-hidden="true" />
          </label>
        )}

        {/* Profile — opens Settings (sign out lives at the foot of the sidebar) */}
        <button
          onClick={() => navigate('/settings')}
          className="sh-avatar"
          aria-label="Open profile settings"
          title={user ? `${user.first_name} ${user.last_name}` : 'Profile'}
        >
          {initials}
        </button>
      </div>
    </header>
  )
}
