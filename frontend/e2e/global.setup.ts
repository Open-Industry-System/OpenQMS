import { mkdirSync, writeFileSync } from "fs";
import path from "path";
import { chromium, type Browser, type Request } from "@playwright/test";
import { getSeedState, accountPassword } from "./fixtures/seed-state";

// frontend package.json is "type":"module" — __dirname is undefined under ESM. Playwright
// runs with cwd = frontend/ (make e2e-run cd's there), so resolve relative to process.cwd().
const STORAGE_DIR = path.resolve(process.cwd(), "e2e/.storage-state");

const ROLES = ["admin", "engineer", "manager", "viewer", "groupadmin"];
const LOGIN_URL = "http://localhost:5174/login";

function isLoginRequest(request: Request) {
  return request.method() === "POST" && new URL(request.url()).pathname === "/api/auth/login";
}

async function login(browser: Browser, username: string) {
  const password = await accountPassword(username);
  for (let attempt = 1; attempt <= 2; attempt++) {
    const context = await browser.newContext();
    const page = await context.newPage();
    let status: number | undefined;
    let transportError: string | undefined;
    page.on("requestfailed", (request) => {
      if (isLoginRequest(request)) transportError = request.failure()?.errorText;
    });
    try {
      await page.goto(LOGIN_URL);
      await page.getByPlaceholder(/用户名|username/i).fill(username);
      await page.getByPlaceholder(/密码|password/i).fill(password);
      const [response] = await Promise.all([
        page.waitForResponse((response) => isLoginRequest(response.request()), { timeout: 12_000 }),
        page.getByRole("button", { name: /登\s*录|login/i }).click({ timeout: 8_000 }),
      ]);
      status = response.status();
      if (!response.ok()) throw new Error("Login API rejected the request");
      await page.waitForURL(/\/(dashboard|capa|fmea)(\/|\?|$)/, { timeout: 12_000 });
      await page.waitForFunction(() => Boolean(localStorage.getItem("access_token")), undefined, { timeout: 5_000 });
      await context.storageState({ path: path.join(STORAGE_DIR, `${username}.json`) });
      return;
    } catch (error) {
      const detail = status === undefined ? transportError ?? "no login response" : `HTTP ${status}`;
      const location = page.url().startsWith("http") ? new URL(page.url()).pathname : page.url();
      const message = `[e2e] ${username} login attempt ${attempt}: ${detail}, page ${location}`;
      if (attempt === 2 || (status !== undefined && ![502, 503, 504].includes(status))) {
        throw new Error(message, { cause: error });
      }
      console.warn(message);
    } finally {
      await context.close();
    }
  }
}

export default async function globalSetup() {
  mkdirSync(STORAGE_DIR, { recursive: true });

  // 1. Credential detection + alert.
  const hasLLM = !!(process.env.LLM_PROVIDER && process.env.LLM_API_KEY);
  if (!hasLLM) {
    // eslint-disable-next-line no-console
    console.warn(
      "\n⚠️  LLM_PROVIDER/LLM_API_KEY not configured → AI specs will be skipped.\n" +
      "   Fill .env.e2e to enable them.\n"
    );
  }
  writeFileSync(
    path.join(STORAGE_DIR, "e2e-env.json"),
    JSON.stringify({ hasLLM, ts: "fixed" })
  );

  // 2. Seed-state presence check.
  try {
    await getSeedState();
  } catch (e) {
    const message = `[e2e] seed-state unreachable: is the e2e stack up and seeded? (${String(e)})`;
    throw new Error(message, { cause: e });
  }

  // 3. UI login per role → storageState.
  const browser = await chromium.launch();
  try {
    for (const username of ROLES) await login(browser, username);
  } finally {
    await browser.close();
  }
}
