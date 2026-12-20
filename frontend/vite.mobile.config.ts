/** Production build of the phone app only: mobile.html becomes the app's index.html. */
import { defineConfig, type Plugin } from 'vite'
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

export default defineConfig({
  plugins: [react(), asIndex],
  resolve: { alias: { '@': path.resolve(__dirname, './src') } },
  // The web app's public/ folder (icons, service worker files) stays out of the phone app.
  publicDir: false,
  build: {
    outDir: 'dist-mobile',
    target: ['es2021', 'chrome100', 'safari14'],
    sourcemap: false,
    rollupOptions: { input: path.resolve(__dirname, 'mobile.html') },
  },
})
