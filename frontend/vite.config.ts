import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      // Link control goes through the PEP, never to Toxiproxy directly: the
      // PEP is where the session, the role and the decision record live. In
      // oidc mode the session cookie passes through the dev proxy as it is.
      // For a header-mode PEP only, set OPENDDIL_DEV_SUBJECT and the proxy
      // adds X-OpenDDIL-Subject; unset, no header is added.
      '/proxies': {
        target: process.env.OPENDDIL_DEV_PEP_URL ?? 'http://localhost:8080',
        changeOrigin: true,
        ...(process.env.OPENDDIL_DEV_SUBJECT
          ? { headers: { 'X-OpenDDIL-Subject': process.env.OPENDDIL_DEV_SUBJECT } }
          : {}),
      },
      '/api': {
        target: 'http://localhost:6066',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, '')
      }
    }
  }
})
