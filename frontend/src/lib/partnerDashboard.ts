/** "across 1 client" / "across 3 clients" — and never "undefined" when the portfolio is empty. */
export function clientCountLabel(totals: { client_count?: number } | undefined | null, fallbackCount = 0): string {
  const n = Number(totals?.client_count ?? fallbackCount) || 0
  return `across ${n} ${n === 1 ? 'client' : 'clients'}`
}

/** True when at least one client lets this accountant see sales figures (or there are no clients yet). */
export function anySalesShown(clients: { sales_hidden?: boolean }[]): boolean {
  return clients.length === 0 || clients.some((c) => !c.sales_hidden)
}
