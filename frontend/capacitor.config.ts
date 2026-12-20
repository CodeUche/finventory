import type { CapacitorConfig } from '@capacitor/cli'

// Set CAP_DEV_URL only for live reload on an emulator. Never set it for a release build.
const devUrl = process.env.CAP_DEV_URL

const config: CapacitorConfig = {
  appId: 'com.auditytechnologies.app',
  appName: 'Audity',
  // Only the phone bundle goes into the app (npm run build:phone).
  webDir: 'dist-mobile',
  server: {
    // Use https scheme so cookies/localStorage behave like a real origin
    androidScheme: 'https',
    ...(devUrl ? { url: devUrl, cleartext: true } : {}),
  },
}

export default config
