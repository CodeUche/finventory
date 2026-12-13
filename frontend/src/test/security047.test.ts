import { describe, it, expect } from 'vitest'
import { isNeverQueued } from '@/lib/neverQueue'
import { csvCell, partnerReportCsv } from '@/lib/partnerDashboard'

describe('neverQueue carries secrets live only', () => {
  it.each([
    '/payments/gateways/', '/payments/gateways/abc/', '/integrations/api-keys/', '/integrations/webhooks/',
    '/einvoicing/config/', '/connectors/slack/config/', '/auth/change-password/', '/auth/mfa/verify/',
  ])('%s is never queued', (u) => expect(isNeverQueued(u)).toBe(true))

  it('ordinary saves can still be queued', () => {
    expect(isNeverQueued('/customers/')).toBe(false)
    expect(isNeverQueued('/sales/invoices/')).toBe(false)
  })
})

describe('csvCell formula guard', () => {
  it.each(['=1+1', '+1', '-1+2', '@SUM(A1)', '\tx', '\rx'])('prefixes %j', (v) => {
    expect(csvCell(v).replace(/^"/, '').startsWith("'")).toBe(true)
  })
  it('quotes cells with a carriage return and leaves plain text and numbers alone', () => {
    expect(csvCell('a\rb')).toBe('"a\rb"')
    expect(csvCell('Acme Ltd')).toBe('Acme Ltd')
    expect(csvCell(-5000)).toBe('-5000')
    expect(csvCell(null)).toBe('')
    expect(csvCell('say "hi", ok')).toBe('"say ""hi"", ok"')
  })
  it('guards an organisation name in the report', () => {
    const csv = partnerReportCsv([{ org_name: '=HYPERLINK("http://x")', plan: 'pro', revenue_this_month: 1, outstanding_balance: -2, overdue_count: 0 }])
    expect(csv.split('\n')[1].startsWith(`"'=HYPERLINK`)).toBe(true)
    expect(csv).toContain(',-2,')
  })
})
