import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e/specs",
  // Owned-runtime acceptance uses its own configuration and fixture.
  testIgnore: ["**/characteristic-correction.spec.ts", "**/r7-pfmea-impact.spec.ts", "**/r7-auto-impact.spec.ts"],
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: 1,
  reporter: "list",
  // String paths (NOT require.resolve) — frontend package.json has "type":"module".
  globalSetup: "./e2e/global.setup.ts",
  globalTeardown: "./e2e/global.teardown.ts",
  use: {
    baseURL: "http://localhost:5174",
    trace: "on-first-retry",
  },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
  ],
});
