import { defineConfig } from '@playwright/test'

const baseURL = 'http://127.0.0.1:18976'

export default defineConfig({
  testDir: './tests',
  use: { baseURL, channel: process.env.PLAYWRIGHT_CHANNEL },
  workers: 1,
  webServer: {
    command: 'uv run python ../tests/browser_fixture.py',
    url: baseURL,
    reuseExistingServer: false,
  },
})
