/**
 * GET requests that ask "has this payment gone through yet?". They must always
 * reach the server. The app keeps GET answers for 5 minutes; if one of these was
 * kept, the first "pending" answer would be replayed for the whole time the
 * screen waits for the payment, and the plan would never unlock.
 */
const LIVE_STATUS_GETS = [/\/subscriptions\/check-payment\//]

export function isLiveStatusUrl(url: string | undefined): boolean {
  if (!url) return false
  return LIVE_STATUS_GETS.some((re) => re.test(url))
}
