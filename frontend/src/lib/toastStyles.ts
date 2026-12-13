/**
 * The toast library (react-hot-toast, through its styling helper goober) writes its CSS into a
 * <style> element while the app runs. The desktop app's content-security policy refuses that, so
 * toasts lost their styling and the console filled with violations.
 *
 * goober writes to whatever `window._goober` holds. We give it a plain holder and apply the CSS
 * through a constructed stylesheet, which the policy allows, so the policy itself stays as it is.
 *
 * Must be imported before anything that imports react-hot-toast (it builds CSS on import).
 * Browsers without constructed stylesheets keep the library's own behaviour.
 */
function install(): void {
  if (typeof document === 'undefined' || typeof CSSStyleSheet === 'undefined') return
  if (!('adoptedStyleSheets' in document) || !('replaceSync' in CSSStyleSheet.prototype)) return

  const sheet = new CSSStyleSheet()
  let css = ''
  const text = {
    get data() { return css },
    set data(next: string) {
      css = next
      sheet.replaceSync(next)
    },
  }
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet]
  ;(window as unknown as { _goober: unknown })._goober = { firstChild: text, parentNode: document.head }
}

install()

export {}
