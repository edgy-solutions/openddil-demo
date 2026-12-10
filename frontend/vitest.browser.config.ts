/// <reference types="vitest" />
// Real-layout tests: run in headless Chromium via Vitest browser mode.
// CI only (see .github/workflows/frontend-layout.yml); not part of `npm test`.
import { defineConfig } from 'vitest/config';

export default defineConfig({
  // Pre-bundle so Vite does not reload the page mid-run while optimising deps.
  optimizeDeps: { include: ['react', 'react-dom', 'react-dom/client', 'react/jsx-dev-runtime', '@testing-library/react'] },
  test: {
    include: ['src/**/__tests__/**/*.browser.test.{ts,tsx}'],
    // Process CSS so Tailwind classes apply; without it the layout test would pass vacuously.
    css: true,
    browser: {
      enabled: true,
      provider: 'playwright',
      headless: true,
      instances: [{ browser: 'chromium' }],
    },
  },
});
