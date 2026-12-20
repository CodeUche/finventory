/** Switches for the phone app. Each one is a decision, not a guess: the reason is beside it. */
import pkg from '../../package.json'

export const APP_VERSION: string = pkg.version

export const FEATURES = {
  /**
   * Add customer, add product and add expense. The phone server no longer accepts them (they
   * are read only there), so the buttons stay hidden. The screens are kept in screens/Forms.tsx.
   * Turn this on only together with the server allow-list entries.
   */
  addRecords: false,
  /**
   * "Pay later" sales. The server refuses them unless MOBILE_ALLOW_CREDIT_SALE is on
   * (default off), so the choice stays hidden until the server switch is on.
   */
  creditSale: false,
} as const

/** The words every screen uses for work that only the desktop app can do. */
export const DESKTOP_ONLY = 'Use the Audity desktop app for this.'
export const OFF_TEXT = 'Phone access is switched off for you. Ask the business owner to switch it on in the Audity desktop app.'
export const VIEW_TEXT = 'You can look at your business here, but not change it. Ask the business owner to give you Full phone access in the Audity desktop app.'
