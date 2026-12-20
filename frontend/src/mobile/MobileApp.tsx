/** Phone app shell: sign in, the five tabs and the screens above them. */
import { type ReactNode } from 'react'
import { House } from '@phosphor-icons/react/dist/csr/House'
import { Receipt } from '@phosphor-icons/react/dist/csr/Receipt'
import { Users } from '@phosphor-icons/react/dist/csr/Users'
import { Package } from '@phosphor-icons/react/dist/csr/Package'
import { DotsThreeOutline } from '@phosphor-icons/react/dist/csr/DotsThreeOutline'
import { signOut, unlock, useSession } from './session'
import { useAutoLock } from './guard'
import { replace, useRoute, type Route, type Tab } from './nav'
import { Guard, Toaster } from './ui'
import SignIn from './screens/SignIn'
import Home from './screens/Home'
import { InvoiceView, SalesList } from './screens/Sales'
import { ProductView, StockList } from './screens/Stock'
import { CustomerList, CustomerView } from './screens/Customers'
import More from './screens/More'
import NewSale from './screens/NewSale'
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
    case 'add-customer': return <AddCustomer />
    case 'add-product': return <AddProduct />
    case 'add-expense': return <AddExpense />
    default: return <Home />
  }
}

function Blocked({ title, text }: { title: string; text: string }) {
  return (
    <div className="auth">
      <div className="brand">AUDITY</div>
      <div className="card stack">
        <h1>{title}</h1>
        <p>{text}</p>
        <button className="btn primary" onClick={() => void signOut()}>Sign out</button>
      </div>
    </div>
  )
}

export default function MobileApp() {
  const session = useSession()
  const route = useRoute()
  const away = useAutoLock(!!session && !session.locked)

  let body: ReactNode
  if (!session) body = <SignIn />
  else if (session.locked) {
    body = (
      <div className="auth">
        <div className="brand">AUDITY</div>
        <div className="card stack">
          <h1>Locked</h1>
          <p>Audity locked itself because you were away.</p>
          <div className="note">Test build: fingerprint and PIN are not built yet, so Unlock does not check who you are.</div>
          <button className="btn primary" onClick={unlock}>Unlock</button>
          <button className="btn text" onClick={() => void signOut()}>Sign out</button>
        </div>
      </div>
    )
  }
  else if (session.user.has_partner_profile) {
    body = <Blocked title="Not available for partner accounts" text="This phone app is for business owners and their teams. Partner and reseller accounts cannot use it." />
  } else if (session.user.must_change_password) {
    body = <Blocked title="Set a new password first" text="This account must set a new password before it can be used here. Ask your Audity contact for help." />
  } else if (!session.org) {
    body = <Blocked title="No business yet" text="This account has no business yet. Ask your Audity contact for help." />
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
      {away && <div className="cover">AUDITY</div>}
    </div>
  )
}
