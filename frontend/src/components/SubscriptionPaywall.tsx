import { useState, useEffect, useRef } from 'react'
import { Lock, RefreshCw, CheckCircle, LayoutGrid } from 'lucide-react'
import toast from 'react-hot-toast'
import { subscriptionApi, bypassNextGets } from '@/services/api'
import { openExternal } from '@/lib/openExternal'
import { useAuthStore } from '@/store/authStore'
import { loadPaystackScript, paymentConflictCode, preloadPaystackScript } from '@/lib/paystack'

const isTauri = typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window

interface SubscriptionData {
  /** Set for members without billing access: the server then sends no ids, prices or dates. */
  restricted?: boolean
  is_trial: boolean
  is_expired: boolean
  plan: {
    id: string
    name: string
    slug: string
    price: string
  }
}

interface Props {
  subscription: SubscriptionData | null
  onDismiss: () => void
  onGoToBilling: () => void
}

export default function SubscriptionPaywall({ subscription, onDismiss, onGoToBilling }: Props) {
  const [loading, setLoading] = useState(false)
  const [verifying, setVerifying] = useState(false)
  // Only the desktop hosted-page flow shows the waiting view. After closing the
  // web popup we keep checking quietly so Renew is available right away.
  const [polling, setPolling] = useState(false)
  const [reference, setReference] = useState<string | null>(null)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  useEffect(() => {
    return () => { if (pollRef.current) clearInterval(pollRef.current) }
  }, [])

  // Download the Paystack script now so the checkout opens the moment the
  // server answers the click (the desktop app uses the hosted page instead).
  useEffect(() => { if (!isTauri) preloadPaystackScript() }, [])

  const stopPolling = () => {
    if (pollRef.current) { clearInterval(pollRef.current); pollRef.current = null }
    setPolling(false)
  }

  /** Called after any successful payment — verify with backend, then dismiss. */
  const handlePaymentSuccess = async (ref: string) => {
    setVerifying(true)
    try {
      await subscriptionApi.verifyPayment(ref)
      stopPolling()
      // Bypass the 5-min GET cache so AppLayout re-fetches fresh subscription state
      bypassNextGets()
      window.dispatchEvent(new CustomEvent('audity:app-refresh'))
      toast.success('Subscription activated! Access restored.')
      onDismiss()
    } catch (err: any) {
      const msg = err?.response?.data?.error ?? 'Payment verification failed'
      toast.error(typeof msg === 'string' ? msg : msg?.message ?? 'Verification failed')
    } finally {
      setVerifying(false)
    }
  }

  /** Poll-based fallback: used after opening external URL (shouldn't normally happen). */
  const handlePollVerify = async (ref: string) => {
    try {
      const { data } = await subscriptionApi.checkPayment(ref)
      if (data.status === 'success') {
        stopPolling()
        bypassNextGets()
        window.dispatchEvent(new CustomEvent('audity:app-refresh'))
        toast.success('Subscription renewed! Access restored.')
        onDismiss()
      }
    } catch { /* keep polling */ }
  }

  const startPolling = (ref: string, { quiet = false } = {}) => {
    stopPolling()
    setPolling(!quiet)
    let attempts = 0
    pollRef.current = setInterval(async () => {
      attempts++
      if (attempts > 100) { stopPolling(); return }
      await handlePollVerify(ref)
    }, 3000)
  }

  const handleRenew = async () => {
    if (!subscription?.plan?.id) return
    setLoading(true)
    try {
      const { data } = await subscriptionApi.initiatePayment(subscription.plan.id)
      const { access_code, reference: ref, public_key, amount_kobo, email, authorization_url } = data

      if (!public_key) {
        toast.error('Paystack public key is not configured. Contact support.')
        return
      }

      setReference(ref)

      // Tauri WebView2 cannot render the Paystack inline iframe — open the hosted
      // checkout page in the system browser and poll for completion instead.
      if (isTauri) {
        await openExternal(authorization_url)
        toast('Payment page opened in your browser. Return here once done.', { duration: 8000 })
        startPolling(ref)
        return
      }

      // Web/browser: use inline Paystack popup so the callback fires in-app
      await loadPaystackScript()
      const handler = window.PaystackPop.setup({
        key: public_key,
        email,
        amount: amount_kobo,
        ref,
        ...(access_code ? { accessCode: access_code } : {}),
        currency: 'NGN',
        onClose: () => {
          toast('Payment cancelled.', { icon: '🚫' })
          // In case the popup was closed after paying.
          startPolling(ref, { quiet: true })
        },
        callback: (response) => {
          handlePaymentSuccess(response.reference)
        },
      })
      handler.openIframe()
    } catch (err: any) {
      const conflict = paymentConflictCode(err)
      const errData = err?.response?.data?.error
      if (conflict === 'payment_already_completed') {
        toast.success(typeof errData === 'string' ? errData : 'Your payment already went through.', { duration: 8000 })
        bypassNextGets()
        window.dispatchEvent(new CustomEvent('audity:app-refresh'))
        onDismiss()
      } else if (conflict === 'payment_in_progress') {
        toast(typeof errData === 'string' ? errData : 'An earlier payment is still being confirmed.', { duration: 8000 })
      } else if (!errData?.message) {
        const msg = typeof errData === 'string' ? errData : err?.message ?? 'Failed to initiate payment'
        toast.error(msg)
      }
    } finally {
      setLoading(false)
    }
  }

  const planName = subscription?.plan?.name ?? 'your plan'
  const isTrial = subscription?.is_trial

  // Only an owner or admin can pay, so everyone else is told who to ask.
  if (subscription?.restricted) {
    return (
      <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 backdrop-blur-sm">
        <div role="alertdialog" aria-labelledby="plan-expired-title"
          className="w-full max-w-md mx-4 bg-surface-900 border border-surface-700 rounded-2xl shadow-2xl p-8 text-center space-y-4">
          <Lock size={28} className="mx-auto text-amber-400" />
          <h2 id="plan-expired-title" className="text-xl font-bold text-white">Subscription Expired</h2>
          <p className="text-slate-400 text-sm">
            The {planName} plan for this business has expired. Ask the owner or an admin to renew it.
          </p>
          <button onClick={() => useAuthStore.getState().logout()} className="btn-secondary mx-auto">Sign out</button>
        </div>
      </div>
    )
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 backdrop-blur-sm">
      <div className="w-full max-w-md mx-4 bg-surface-900 border border-surface-700 rounded-2xl shadow-2xl p-8 text-center space-y-6">
        <div className="flex justify-center">
          <div className="w-16 h-16 rounded-full bg-amber-500/10 border border-amber-500/30 flex items-center justify-center">
            <Lock size={28} className="text-amber-400" />
          </div>
        </div>

        <div className="space-y-2">
          <h2 className="text-xl font-bold text-white">
            {isTrial ? 'Free Trial Ended' : 'Subscription Expired'}
          </h2>
          <p className="text-slate-400 text-sm leading-relaxed">
            {isTrial
              ? `Your 30-day free trial on the ${planName} plan has ended.`
              : `Your ${planName} subscription has expired.`}
            {' '}Renew to continue using all features.
          </p>
        </div>

        {verifying ? (
          <div className="flex items-center justify-center gap-3 py-3 bg-surface-800 rounded-xl border border-surface-600">
            <RefreshCw size={16} className="text-brand-400 animate-spin" />
            <span className="text-sm text-slate-300">Confirming payment…</span>
          </div>
        ) : !polling ? (
          <div className="space-y-3">
            {/* Primary: renew the same plan */}
            <button
              onClick={handleRenew}
              disabled={loading}
              className="btn-primary w-full py-3 text-base disabled:opacity-50"
            >
              {loading ? (
                <span className="flex items-center justify-center gap-2">
                  <RefreshCw size={16} className="animate-spin" /> Opening payment…
                </span>
              ) : (
                `Renew ${planName} Plan`
              )}
            </button>

            {/* Secondary: pick a different plan — restricted billing-only access */}
            <button
              onClick={onGoToBilling}
              disabled={loading}
              className="w-full py-2.5 text-sm text-slate-300 border border-surface-600 rounded-xl hover:bg-surface-700/50 transition-colors flex items-center justify-center gap-2 disabled:opacity-40"
            >
              <LayoutGrid size={14} />
              Choose a different plan
            </button>
          </div>
        ) : (
          <div className="space-y-3">
            <div className="flex items-center justify-center gap-3 py-3 bg-surface-800 rounded-xl border border-surface-600">
              <RefreshCw size={16} className="text-brand-400 animate-spin" />
              <span className="text-sm text-slate-300">Waiting for payment confirmation…</span>
            </div>
            <button
              onClick={() => reference && handlePaymentSuccess(reference)}
              disabled={verifying}
              className="w-full py-2.5 text-sm text-brand-400 border border-brand-500/30 rounded-xl hover:bg-brand-500/10 transition-colors flex items-center justify-center gap-2 disabled:opacity-50"
            >
              <CheckCircle size={15} />
              I&apos;ve completed payment
            </button>
            <button
              onClick={handleRenew}
              disabled={loading}
              className="w-full py-2.5 text-sm text-slate-300 border border-surface-600 rounded-xl hover:bg-surface-700/50 transition-colors disabled:opacity-50"
            >
              {loading ? 'Opening payment…' : 'Open the payment page again'}
            </button>
          </div>
        )}

        <p className="text-xs text-slate-600">
          Payment is processed securely by Paystack. Your access will be restored instantly after confirmation.
        </p>
      </div>
    </div>
  )
}
