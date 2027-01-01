import { defineConfig, devices } from '@playwright/test';

// Owned pytest fixture supplies allocated Vite/backend ports. No shared global
// setup/teardown, e2e reset endpoint, Docker lifecycle or conventional 5174 port.
export default defineConfig({
  testDir: './e2e/specs',
  testMatch: [
    '**/agent/readonly-sidebar.spec.ts',
    '**/agent/quality-agent-product-gates.ts',
    '**/agent/task-attachments.spec.ts',
    '**/capa/d4-text-preview.spec.ts',
    '**/capa/outcome-review.spec.ts',
    '**/agent/r5-collaboration.spec.ts',
    '**/agent/r5-checkpoint-withdrawal.spec.ts',
    '**/capa/r6-entry-switch.spec.ts',
    '**/capa/r7-pfmea-impact.spec.ts',
    '**/capa/r7-auto-impact.spec.ts',
  ],
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 120000,
  reporter: 'list',
  outputDir: process.env.AGENT_BROWSER_ARTIFACTS,
  use: {
    baseURL: process.env.AGENT_BROWSER_URL,
    screenshot: 'only-on-failure',
    trace: 'off',
  },
  projects: [{
    name: 'owned-chromium',
    use: {
      ...devices['Desktop Chrome'],
      launchOptions: process.env.OPENQMS_AGENT_BROWSER_EXECUTABLE
        ? { executablePath: process.env.OPENQMS_AGENT_BROWSER_EXECUTABLE }
        : {},
    },
  }],
});
