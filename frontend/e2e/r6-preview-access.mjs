// Local-only HTTPS check for the trusted R6 overlay. No shared site, tenant or model.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { chromium } from 'playwright';

const reportId = randomUUID();
const sourceId = randomUUID();
const directory = mkdtempSync(join(tmpdir(), 'r6-browser-'));
const config = readFileSync(new URL('../../deploy/r6-preview/Caddyfile', import.meta.url), 'utf8');
const proxy = config.replace(':8080 {', 'https://localhost:8080 {\n tls /test/cert /test/key')
  .replace('backend:8000', '127.0.0.1:8888')
  .replace('r6-access:18565', '127.0.0.1:8889');
assert.ok(proxy.includes('127.0.0.1:8888'));

async function check(browser, expires, expired) {
  const env = {
    R6_REPORT_ID: reportId, R6_FMEA_ID: sourceId, R6_BROWSER_EXPIRES: String(expires),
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
    const headers = { Authorization: 'Bearer engineer', 'X-Tenant-ID': 'other',
      Cookie: 'untrusted=value', 'X-R6-Browser-Grant': 'stale' };
    const report = '/api/capa/' + reportId;
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    async function waitForCaddy() {
      for (let i = 0; i < 40; i++) {
        if ((await request.get('/api/health').catch(() => null))?.ok()) return;
        await new Promise(resolve => setTimeout(resolve, 150));
      }
      throw new Error('Caddy did not start');
    }
    await waitForCaddy();
    assert.equal((await request.post('/api/auth/logout')).status(), 200);
    // Only the backend echo accepts a non-engineer. A second identity check would reject it.
    const other = { ...headers, Authorization: 'Bearer manager' };
    const document = '/api/fmea/' + randomUUID();
    for (const [method, path] of [
      ['POST', '/api/auth/login'], ['GET', report], ['GET', '/api/product-lines'],
      ['GET', '/api/fmea?page=1'], ['GET', '/api/fmea/' + sourceId], ['PUT', document],
      ['GET', '/api/spc/inspection-characteristics'], ['POST', '/api/management-reviews'],
      ['POST', '/api/collaboration/heartbeat'],
    ]) {
      const res = await request.fetch(path, { method, headers: other });
      assert.equal(res.status(), expired ? 403 : 200, path);
      if (!expired) assert.equal(await res.text(), 'r6-test||');
    }
    for (const path of ['/api/auth/register', '/api/admin/ai-config', '/api/agent/runtime/claim',
      '/api/management-reviews/' + randomUUID() + '/report/generate', document + '/recommend',
      '/api/fmea/' + sourceId + '/transition', '/api/fmea/' + sourceId.replaceAll('-', '')]) {
      assert.equal((await request.post(path, { headers })).status(), 403, path);
    }
    assert.equal((await request.put('/api/fmea/' + sourceId, { headers })).status(), 403);
    assert.equal((await request.post('/api/product-lines', { headers })).status(), 403);
    assert.equal((await request.get('/api/agent/tasks/installations?report_id=' + reportId,
      { headers })).status(), expired ? 403 : 200);
    assert.equal((await request.put(report)).status(), 403);
    assert.equal((await request.get('/api/search/semantic', { headers })).status(), 403);
    assert.equal((await request.get('/api/agent/assistant', { headers })).status(), 403);
    assert.equal((await request.post('/api/agent/assistant/extra', { headers })).status(), 403);
    assert.equal((await request.post('/__r6/authorize', { headers })).status(), 404);
    assert.equal((await request.post('/api/capa/' + randomUUID() + '/advance', { headers })).status(), 403);
    for (const actor of ['', 'Bearer viewer', 'Bearer manager']) {
      for (const path of ['/api/agent/tasks', '/api/agent/assistant', report + '/advance']) {
        assert.equal((await request.post(path, { headers: { Authorization: actor } })).status(), 403);
      }
    }
    for (const path of ['/api/agent/tasks', '/api/agent/assistant', report + '/advance']) {
      const res = await request.post(path, { headers, data: { test: true } });
      assert.equal(res.status(), expired ? 403 : 200);
      if (!expired) assert.equal(await res.text(), 'r6-test||');
    }
    if (!expired) {
      await page.goto('/capa/' + reportId);
      await page.frameLocator('iframe').getByRole('button').click();
      await page.waitForURL(baseURL + '/capa/' + reportId + '?r6=1');
    }
    await context.close();
  } finally {
    docker('rm', '-f', id);
  }
}

let browser;
try {
  // Echo only at a loopback upstream in this disposable container.
  writeFileSync(join(directory, 'Caddyfile'), proxy.replace('root * /srv', 'root * /test/site') + '\n:8888 {\n'
    + ' respond "{http.request.header.X-Tenant-ID}|{http.request.header.Cookie}|{http.request.header.X-R6-Browser-Grant}"\n}\n'
    + ':8889 {\n @ok header Authorization "Bearer engineer"\n respond @ok 204\n respond 403\n}\n');
  execFileSync('mkdir', [join(directory, 'site')]);
  writeFileSync(join(directory, 'site/index.html'), '<button onclick="history.pushState(null,&quot;&quot;,&quot;/dashboard&quot;)">Sign in</button>');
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
