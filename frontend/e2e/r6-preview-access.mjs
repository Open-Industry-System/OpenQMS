// Local-only HTTPS check for the trusted R6 overlay. No shared site, tenant or model.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { randomBytes, randomUUID } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { chromium } from 'playwright';

const token = () => randomBytes(36).toString('base64url');
const directory = mkdtempSync(join(tmpdir(), 'r6-browser-'));
const config = readFileSync(new URL('../../deploy/r6-preview/Caddyfile', import.meta.url), 'utf8');
const proxy = config.replace(':8080 {', 'https://localhost:8080 {\n tls /test/cert /test/key')
  .replace('backend:8000', '127.0.0.1:8888');
assert.ok(proxy.includes('127.0.0.1:8888'));

async function check(browser, expires, expired) {
  const env = {
    R6_BROWSER_GRANT: token(), R6_BROWSER_SESSION: token(), R6_BROWSER_EXPIRES: String(expires),
    R6_LEASE: 'a'.repeat(32), R6_TENANT: 'r6-test',
  };
  const docker = (...args) => execFileSync('docker', args, {
    encoding: 'utf8', env: { ...process.env, ...env }, timeout: 30_000,
  }).trim();
  const id = docker('run', '-d', '--rm', '--pull=never', '-p', '127.0.0.1::8080',
    '-v', directory + ':/test:ro', ...Object.keys(env).flatMap(key => ['-e', key]),
    'caddy:2-alpine', 'caddy', 'run', '--config', '/test/Caddyfile');
  try {
    const port = docker('port', id, '8080/tcp').split(':').at(-1);
    const baseURL = 'https://localhost:' + port;
    const context = await browser.newContext({ ignoreHTTPSErrors: true, baseURL });
    const request = context.request;
    const task = () => request.post('/api/agent/tasks', { headers: { 'X-Tenant-ID': 'other' } });
    const authorize = value => request.post('/__r6/authorize', { headers: { 'X-R6-Browser-Grant': value } });
    const report = '/api/capa/' + randomUUID();
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    await page.goto('/api/health');
    assert.equal((await request.post('/api/auth/login')).status(), 200);
    assert.equal((await request.get(report)).status(), 200);
    assert.equal((await request.put(report)).status(), 403);
    assert.equal((await request.get('/api/search/semantic')).status(), 403);
    assert.equal((await task()).status(), 403);
    assert.equal((await authorize(token())).status(), 403);
    assert.equal((await context.cookies()).length, 0);
    if (expired) {
      assert.equal((await authorize(env.R6_BROWSER_GRANT)).status(), 403);
      await context.addCookies([{ name: '__Host-OpenQMS-R6', value: env.R6_BROWSER_SESSION,
        url: baseURL, secure: true, httpOnly: true, sameSite: 'Strict' }]);
      assert.equal((await task()).status(), 403);
    } else {
      await page.goto('/__r6/open#' + env.R6_BROWSER_GRANT);
      await page.waitForURL('**/login');
      const [cookie] = await context.cookies();
      assert.ok(cookie.secure && cookie.httpOnly && cookie.sameSite === 'Strict');
      assert.equal(await (await task()).text(), 'r6-test||');
      await request.post('/api/auth/logout');
      await request.post('/api/auth/login');
      assert.equal((await task()).status(), 403);
      assert.equal((await authorize(env.R6_BROWSER_GRANT)).status(), 204);
      assert.equal((await task()).status(), 200);
    }
    await context.close();
  } finally {
    docker('rm', '-f', id);
  }
}

let browser;
try {
  // Echo only at a loopback upstream in this disposable container.
  writeFileSync(join(directory, 'Caddyfile'), proxy + '\n:8888 {\n'
    + ' respond "{http.request.header.X-Tenant-ID}|{http.request.header.Cookie}|{http.request.header.X-R6-Browser-Grant}"\n}\n');
  execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', 'key',
    '-out', 'cert', '-subj', '/CN=localhost', '-days', '1'], { cwd: directory, stdio: 'ignore' });
  browser = await chromium.launch();
  await check(browser, Math.floor(Date.now() / 1000) + 120, false);
  await check(browser, 1, true);
  console.log('R6 preview access checks passed');
} finally {
  await browser?.close();
  rmSync(directory, { recursive: true, force: true });
}
