import toast from 'react-hot-toast'

/** The business's own webhook address for its payment provider. Shown once the keys are saved. */
export default function GatewayWebhookUrl({ url }: { url?: string }) {
  if (!url) return <p className="text-xs text-slate-500">Save your keys to get your webhook address.</p>
  const copy = () => {
    navigator.clipboard.writeText(url)
      .then(() => toast.success('Webhook address copied'))
      .catch(() => toast.error('Could not copy. Select the address and copy it yourself.'))
  }
  return (
    <div>
      <label className="label" htmlFor="gateway-webhook-url">Your webhook address</label>
      <div className="flex gap-2">
        <input id="gateway-webhook-url" className="input font-mono text-sm" readOnly value={url}
          onFocus={(e) => e.target.select()} />
        <button type="button" onClick={copy} className="btn-secondary">Copy</button>
      </div>
      <p className="text-xs text-slate-500 mt-1">
        Paste this into the webhook URL box in your Paystack dashboard. It confirms your customers' payments faster. An address you set up earlier still works.
      </p>
    </div>
  )
}
