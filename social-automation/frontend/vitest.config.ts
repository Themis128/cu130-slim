import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import path from 'path'

export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    // CI on the self-hosted runners shares an 11GB host with the browser
    // estate + up to 3 parallel runner jobs; unbounded forks (one per CPU,
    // each a full jsdom node process) starve the host and vitest fails with
    // "Timeout waiting for worker to respond" (flake class 2026-12-09).
    // Cap worker fan-out in CI only — local dev keeps full parallelism.
    ...(process.env.CI
      ? { pool: 'forks' as const, maxWorkers: 2, minWorkers: 1 }
      : {}),
    setupFiles: ['./vitest.setup.tsx'],
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    coverage: {
      provider: 'v8',
      reporter: ['text', 'json', 'html'],
      include: ['src/**/*.{ts,tsx}'],
      exclude: [
        'src/**/*.d.ts',
        'src/**/*.test.{ts,tsx}',
        'src/**/*.spec.{ts,tsx}',
        'src/app/**',
        'src/components/ui/**',
      ],
      thresholds: {
        // Measured 2026-10: lines 99.78, functions 99.89, branches 98.24,
        // statements 99.49. Gates sit just below so regressions fail CI.
        lines: 99.5,
        functions: 99.5,
        branches: 97.5,
        statements: 99.2,
      },
    },
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
})
