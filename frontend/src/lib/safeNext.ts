/**
 * The `?next=` target after sign-in, only when it is a path inside this app.
 * Anything that could leave the site (a full address, `//host`, backslashes or
 * control characters the browser would reinterpret) gives null.
 */
export function safeNextPath(next: string | null | undefined): string | null {
  // eslint-disable-next-line no-control-regex
  if (!next || !next.startsWith('/') || next.startsWith('//') || /[\\\u0000-\u001f]/.test(next)) return null
  const origin = window.location.origin
  try {
    const url = new URL(next, origin)
    return url.origin === origin ? url.pathname + url.search + url.hash : null
  } catch {
    return null
  }
}
