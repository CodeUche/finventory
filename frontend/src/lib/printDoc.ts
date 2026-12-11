/**
 * Printing without the browser's own header and footer (date, page title and the
 * app's address, e.g. "tauri.localhost/pos/till").
 *
 * Chromium draws those in the page margin unless the page claims the margin
 * itself: either `@page { margin: 0 }`, or empty margin boxes, which keep a real
 * margin on every page. The main window gets this from index.css.
 *
 * Documents printed from an iframe need one more step: the desktop app's content
 * security policy blocks <style> elements, so their @page rule is ignored there.
 * A stylesheet built in script is allowed, so the document's rules are applied
 * that way as well.
 */

/** Empty margin boxes: nothing is drawn, and the browser's header/footer has nowhere to go. */
export const BLANK_MARGIN_BOXES =
  '@top-left{content:""}@top-center{content:""}@top-right{content:""}' +
  '@bottom-left{content:""}@bottom-center{content:""}@bottom-right{content:""}'

/** True when the engine understands margin boxes (Chromium 131+). */
export function supportsMarginBoxes(win: Window = window): boolean {
  return 'CSSMarginRule' in win
}

/** Add rules to a document in a way the content security policy allows. */
function adopt(win: Window, css: string): void {
  const Sheet = (win as Window & typeof globalThis).CSSStyleSheet
  if (!Sheet || !('adoptedStyleSheets' in win.document)) return
  const sheet = new Sheet()
  sheet.replaceSync(css)
  win.document.adoptedStyleSheets = [...win.document.adoptedStyleSheets, sheet]
}

/**
 * Apply a print document's own <style> rules despite the policy. `margin` is
 * for paged documents: on an engine without margin boxes it becomes body padding
 * on a zero-margin page, so no browser header can appear there either.
 */
export function applyPrintStyles(win: Window, margin?: string): void {
  try {
    const css = Array.from(win.document.querySelectorAll('style'), (s) => s.textContent ?? '').join('\n')
    if (css) adopt(win, css)
    if (margin && !supportsMarginBoxes(win)) adopt(win, `@page{margin:0}@media print{body{padding:${margin}}}`)
  } catch { /* print anyway */ }
}

/** For the main window: engines without margin boxes get a zero page margin and body padding. */
export function installPrintFallback(win: Window = window): void {
  if (supportsMarginBoxes(win)) return
  try { adopt(win, '@page{margin:0}@media print{body{padding:12mm}}') } catch { /* nothing to add */ }
}

/** Print a complete HTML document from a hidden iframe (popups are blocked in the app shells). */
export function printHtml(html: string, options: { margin?: string } = {}): void {
  const frame = document.createElement('iframe')
  frame.setAttribute('aria-hidden', 'true')
  frame.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0;'
  document.body.appendChild(frame)

  const cleanup = () => { if (frame.parentNode) frame.parentNode.removeChild(frame) }

  frame.onload = () => {
    let cleaned = false
    const cleanupOnce = () => { if (!cleaned) { cleaned = true; cleanup() } }
    try {
      // Tear the frame down only once printing has finished. On the desktop (WebView2) the
      // print dialog stays open after print() returns, and removing the frame under it
      // (an old fixed 1.5 s timer) can crash the renderer. A long timer is the fallback
      // for shells that never raise `afterprint`.
      const win = frame.contentWindow
      if (!win) return
      applyPrintStyles(win, options.margin)
      win.addEventListener('afterprint', () => window.setTimeout(cleanupOnce, 500))
      win.focus()
      win.print()
    } finally {
      window.setTimeout(cleanupOnce, 120_000)
    }
  }

  const doc = frame.contentDocument
  if (!doc) { cleanup(); return }
  doc.open(); doc.write(html); doc.close()
}
