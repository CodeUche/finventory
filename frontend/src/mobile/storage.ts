/**
 * The phone's one small on-device store (the WebView's localStorage, private to this app: the Android
 * build has backups switched off). Only things that are safe to keep go here: the waiting-to-send list,
 * the PIN check value and a random phone id. Never a sign-in pass.
 * It never throws: if the phone refuses to store, the app keeps working from memory.
 */
const memory = new Map<string, string>()

export function readText(key: string): string | null {
  try {
    const v = window.localStorage.getItem(key)
    if (v !== null) return v
  } catch {
    // Storage refused: fall through to memory.
  }
  return memory.get(key) ?? null
}

export function writeText(key: string, value: string): void {
  memory.set(key, value)
  try {
    window.localStorage.setItem(key, value)
  } catch {
    // Kept in memory only.
  }
}

export function removeText(key: string): void {
  memory.delete(key)
  try {
    window.localStorage.removeItem(key)
  } catch {
    // Nothing to do.
  }
}

export function readJson<T>(key: string, fallback: T): T {
  const text = readText(key)
  if (text === null) return fallback
  try {
    return JSON.parse(text) as T
  } catch {
    return fallback
  }
}

export function writeJson(key: string, value: unknown): void {
  writeText(key, JSON.stringify(value))
}
