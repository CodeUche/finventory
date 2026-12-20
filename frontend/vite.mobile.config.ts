/** Production build of the phone app only: mobile.html becomes the app's index.html. */
import { defineConfig, loadEnv, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

const asIndex: Plugin = {
  name: 'mobile-html-as-index',
  enforce: 'post',
  generateBundle(_options, bundle) {
    const page = bundle['mobile.html']
    if (page) page.fileName = 'index.html'
  },
}

/**
 * A release phone bundle must talk to the live server over https, and its page may only talk to that host.
 * Mode "phonelocal" (npm run build:phone:local) is for testing on a laptop: it keeps the same-site /api path.
 */
function releaseRules(mode: string): Plugin {
  const local = mode === 'phonelocal'
  return {
    name: 'phone-release-rules',
    config(_c, env) {
      const api = loadEnv(env.mode, process.cwd(), '').VITE_API_BASE_URL ?? process.env.VITE_API_BASE_URL ?? ''
      if (!local && !/^https:\/\/[^/]/.test(api)) {
        throw new Error('build:phone refused: VITE_API_BASE_URL must start with https:// (it is "' + api + '"). ' +
          'Use the default mode (.env.cloud), or npm run build:phone:local for a local test bundle.')
      }
      return { define: { __PHONE_RELEASE__: JSON.stringify(!local) } }
    },
    transformIndexHtml(html) {
      const connect = local ? "'self'" : 'https://api.auditytechnologies.com'
      return html.replace('%CONNECT_SRC%', connect)
    },
  }
}

export default defineConfig(({ mode }) => ({
  plugins: [react(), asIndex, releaseRules(mode)],
  resolve: { alias: { '@': path.resolve(__dirname, './src') } },
  // The web app's public/ folder (icons, service worker files) stays out of the phone app.
  publicDir: false,
  build: {
    outDir: 'dist-mobile',
    target: ['es2021', 'chrome100', 'safari14'],
    sourcemap: false,
    rollupOptions: { input: path.resolve(__dirname, 'mobile.html') },
  },
}))
