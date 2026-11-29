import { useEffect, useState } from 'react'

/** Light online/offline flag with no side effects (useNetworkStatus owns the toasts and the sync). */
export function useIsOnline(): boolean {
  const [online, setOnline] = useState(() => (typeof navigator === 'undefined' ? true : navigator.onLine !== false))
  useEffect(() => {
    const on = () => setOnline(true)
    const off = () => setOnline(false)
    window.addEventListener('online', on)
    window.addEventListener('offline', off)
    return () => { window.removeEventListener('online', on); window.removeEventListener('offline', off) }
  }, [])
  return online
}

export const OFFLINE_MONEY_MESSAGE = 'Connect to the internet to do this. Money going back to a customer cannot be saved offline.'
