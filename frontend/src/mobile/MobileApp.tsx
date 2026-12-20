/** Phone app shell: sign in, the five tabs and the screens above them. */
import { useEffect, useState, type ReactNode } from 'react'
import { House } from '@phosphor-icons/react/dist/csr/House'
import { Receipt } from '@phosphor-icons/react/dist/csr/Receipt'
import { Users } from '@phosphor-icons/react/dist/csr/Users'
import { Package } from '@phosphor-icons/react/dist/csr/Package'
import { DotsThreeOutline } from '@phosphor-icons/react/dist/csr/DotsThreeOutline'
import { chooseBusiness, refreshAccess, useSession, type Business } from './session'
import { hasPin, usePinVersion } from './pin'
import { LockScreen, PinPrompt, PinSetup } from './screens/Lock'
import { SignOutButton } from './screens/SignOutButton'
import Phones from './screens/Phones'
import DeleteAccount from './screens/DeleteAccount'
import { FEATURES, OFF_TEXT } from './config'
import { useAutoLock } from './guard'
import { replace, useRoute, type Route, type Tab } from './nav'
import { Guard, Toaster, toast } from './ui'
import { startQueueRunner } from './queue'
import { warmForSales } from './warm'
import SignIn from './screens/SignIn'
import Home from './screens/Home'
import { InvoiceView, SalesList } from './screens/Sales'
import { ProductView, StockList } from './screens/Stock'
import { CustomerList, CustomerView } from './screens/Customers'
import More from './screens/More'
import NewSale from './screens/NewSale'
import RecordPayment from './screens/RecordPayment'
import Waiting from './screens/Waiting'
import { AddCustomer, AddExpense, AddProduct } from './screens/Forms'

const TABS: [Tab, string, typeof House][] = [
  ['home', 'Home', House],
  ['sales', 'Sales', Receipt],
  ['customers', 'Customers', Users],
  ['stock', 'Stock', Package],
  ['more', 'More', DotsThreeOutline],
]

function screenFor(route: Route): ReactNode {
  switch (route.name) {
    case 'sales': return <SalesList />
    case 'invoice': return <InvoiceView id={route.id} />
    case 'stock': return <StockList />
    case 'product': return <ProductView id={route.id} />
    case 'customers': return <CustomerList />
    case 'customer': return <CustomerView id={route.id} />
    case 'more': return <More />
    case 'new-sale': return <NewSale />
    case 'record-payment': return <RecordPayment id={route.id} />
    case 'waiting': return <Waiting />
    case 'phones': return <Phones />
    case 'delete-account': return <DeleteAccount />
    case 'add-customer': return FEATURES.addRecords ? <AddCustomer /> : <Home />
    case 'add-product': return FEATURES.addRecords ? <AddProduct /> : <Home />
    case 'add-expense': return FEATURES.addRecords ? <AddExpense /> : <Home />
    default: return <Home />
  }
}

function PickBusiness({ businesses }: { businesses: Business[] }) {
  return (
    <div className="auth">
      <div className="brand">AUDITY</div>
      <div className="card stack">
        <h1>Pick a business</h1>
        <p className="muted">Which business do you want to work in?</p>
        {businesses.map((b) => {
          const ok = !b.blocked && b.mobile_level !== 'off'
          return (
            <button key={b.id} className="btn outline" disabled={!ok} onClick={() => chooseBusiness(b.id)}>
              {b.name}{ok ? '' : ' (phone access is off)'}
            </button>
          )
        })}
        <SignOutButton className="btn text" />
      </div>
    </div>
  )
}

function Blocked({ title, text, recheck }: { title: string; text: string; recheck?: boolean }) {
  const [busy, setBusy] = useState(false)
  return (
    <div className="auth">
      <div className="brand">AUDITY</div>
      <div className="card stack">
        <h1>{title}</h1>
        <p>{text}</p>
        {recheck && (
          <button className="btn outline" disabled={busy} onClick={() => { setBusy(true); void refreshAccess().finally(() => setBusy(false)) }}>
            {busy && <span className="spin" />}Check again
          </button>
        )}
        <SignOutButton />
      </div>
    </div>
  )
}

export default function MobileApp() {
  const session = useSession()
  const route = useRoute()
  usePinVersion()
  const away = useAutoLock(!!session && !session.locked)
  const signedIn = !!session
  // The owner can change the phone level at any time: look again when the app comes forward and every 30 seconds.
  useEffect(() => {
    if (!signedIn) return undefined
    const look = () => { void refreshAccess() }
    const onVisible = () => { if (document.visibilityState === 'visible') look() }
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('online', look)
    const timer = setInterval(look, 30_000)
    return () => { document.removeEventListener('visibilitychange', onVisible); window.removeEventListener('online', look); clearInterval(timer) }
  }, [signedIn])
  const orgKey = session?.org?.id
  useEffect(() => {
    if (!orgKey) return undefined
    warmForSales()
    return startQueueRunner((r) => {
      if (r.sent) toast(r.sent === 1 ? '1 saved item was sent.' : `${r.sent} saved items were sent.`)
      if (r.failed) toast('Something saved on this phone could not be sent. Open Waiting to send.')
    })
  }, [orgKey])

  let body: ReactNode
  if (!session) body = <SignIn />
  else if (!hasPin(session.user.id)) body = <PinSetup userId={session.user.id} />
  else if (session.locked) body = <LockScreen userId={session.user.id} />
  else if (!session.org) {
    body = <PickBusiness businesses={session.businesses} />
  } else if (session.level === 'off') {
    body = <Blocked title="Phone access is off" text={OFF_TEXT} recheck />
  } else {
    const tab = TABS.find(([id]) => id === route.name)
    body = (
      <>
        {screenFor(route)}
        {tab && (
          <nav className="nav">
            {TABS.map(([id, label, Icon]) => (
              <button key={id} aria-current={id === route.name ? 'page' : undefined} onClick={() => replace({ name: id })}>
                <span className="pip"><Icon size={24} weight={id === route.name ? 'fill' : 'regular'} /></span>
                {label}
              </button>
            ))}
          </nav>
        )}
      </>
    )
  }
  return (
    <div className="app">
      <Guard>{body}</Guard>
      <Toaster />
      <PinPrompt />
      {away && <div className="cover">AUDITY</div>}
    </div>
  )
}
