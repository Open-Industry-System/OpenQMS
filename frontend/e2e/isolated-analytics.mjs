// Run against a temporary, opted-in production build. No network passthrough.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { chromium, expect } from "@playwright/test";

const app = "https://qms.smartindustry.world";
const metrics = "https://metrics.smartindustry.world";
const endpoint = "https://a7s.ai/api/event";
const tags = "?utm_source=github&utm_medium=about&utm_campaign=openqms_demo";
const dist = resolve(process.argv[2]);
const site = resolve("../deploy/metrics/site");
const policy = file => readFileSync("../deploy/" + file, "utf8").match(/Content-Security-Policy "([^"]+)"/)[1];
const appPolicy = policy("Caddyfile");
assert.equal(appPolicy, policy("production-edge-Caddyfile"));
const framePolicy = policy("metrics/Caddyfile");
const user = {
  user_id: "private-user", username: "viewer", role_key: "viewer", display_name: "private-name",
  permissions: { dashboard: 1, fmea: 1, spc: 1, capa: 1, supplier: 1 }, factories: [], product_lines: [],
};
const claims = { sub: user.user_id, sid: "private-session", exp: Date.now() / 1000 + 300 };
const token = "header." + Buffer.from(JSON.stringify(claims)).toString("base64url") + ".fixture";

async function check(browser, mode) {
  const origin = mode === "preview" ? "https://preview.invalid" : app;
  const ctx = await browser.newContext({ serviceWorkers: "block", viewport: { width: 390, height: 844 } });
  const page = await ctx.newPage();
  page.setDefaultTimeout(15000);
  const events = [], unexpected = [], errors = [];
  let frames = 0, attempts = 0;
  page.on("pageerror", err => errors.push(err.message));
  await ctx.route("**/*", async route => {
    const req = route.request();
    const { origin: host, pathname } = new URL(req.url());
    if (host === origin) {
      if (pathname === "/api/auth/login") {
        if (++attempts === 1) return route.fulfill({ status: 401, json: {} });
        return route.fulfill({ json: { user, access_token: token } });
      }
      if (pathname === "/api/auth/me") return route.fulfill({ json: user });
      if (pathname.startsWith("/api/")) return route.fulfill({ json: { items: [], total: 0 } });
      return route.fulfill({
        path: dist + (pathname.startsWith("/assets/") ? pathname : "/index.html"),
        headers: { "Content-Security-Policy": appPolicy },
      });
    }
    if (host === metrics && ["/", "/bridge.js", "/a7s-privacy.js"].includes(pathname)) {
      if (pathname === "/") frames++;
      if (mode === "blocked" && pathname === "/a7s-privacy.js") return route.abort();
      if ((await req.allHeaders()).referer) unexpected.push("frame referrer");
      return route.fulfill({
        path: site + (pathname === "/" ? "/index.html" : pathname),
        headers: { "Content-Security-Policy": framePolicy, "Referrer-Policy": "no-referrer" },
      });
    }
    if (req.url() === endpoint && req.method() === "POST") {
      const h = await req.allHeaders();
      if (h.origin !== metrics || h.referer || h.authorization || h.cookie) unexpected.push("unsafe headers");
      events.push(req.postDataJSON());
      return route.fulfill({ status: 204, headers: { "Access-Control-Allow-Origin": "*" } });
    }
    // The application's existing remote font stylesheets are unnecessary for this test.
    if (req.frame() === page.mainFrame() && req.resourceType() === "stylesheet"
      && ["https://fonts.googleapis.com", "https://cdn.jsdelivr.net"].includes(host)) return route.abort();
    unexpected.push(host + pathname);
    return route.abort();
  });

  try {
    await page.goto(origin + "/" + tags + "&token=private-value#private-fragment", {
      referer: "https://github.com/private-repo",
    });
    await page.locator("footer").scrollIntoViewIfNeeded();
    await page.locator("a.public-home__button--primary").first().click();
    await page.locator("input[id$=username]").fill(user.username);
    await page.locator("input[type=password]").fill("fixture-only");
    const submit = page.locator("button[type=submit]");
    const failure = page.waitForResponse(res => res.status() === 401);
    await submit.click();
    await failure;
    await submit.click();
    await page.waitForURL(origin + "/dashboard");
    assert.equal(frames, mode === "preview" ? 0 : 1);
    assert.equal(await page.evaluate(() => typeof window.a7s), "undefined");

    if (mode === "enabled") {
      const names = () => events.map(e => e.n === "pageview" ? new URL(e.u).pathname : e.n);
      const funnel = ["/", "demo_clicked", "engagement", "/login", "login_succeeded", "/dashboard"];
      await expect.poll(names).toEqual(funnel);
      assert.equal(new Set(events.map(e => e.v)).size, 1);
      assert.ok(events[0].v);
      assert.ok([75, 100].includes(Number(events[2].p.scroll_depth)));
      assert.equal(Number(events[2].p.engagement_time_ms) % 1000, 0);
      for (const e of events) {
        assert.equal(new URL(e.u).search, e.u.endsWith("/dashboard") ? "" : tags);
        assert.equal(e.r, "https://github.com");
        assert.equal(e.w, 390);
      }
      const frame = page.frame({ url: metrics + "/" });
      assert.equal(await page.evaluate(() => localStorage.getItem("access_token")), token);
      const isolated = await frame.evaluate(() => {
        const access = read => { try { return read(); } catch (error) { return error.name; } };
        return [document.referrer, localStorage.getItem("access_token"),
          access(() => parent.document.title), access(() => parent.localStorage.getItem("access_token"))];
      });
      assert.deepEqual(isolated, ["", null, "SecurityError", "SecurityError"]);

      // Drive the real router, including the permission checks before module entry.
      for (const [path, group] of [["/fmea", "planning"], ["/spc", "shopfloor"],
        ["/capa", "customer"], ["/suppliers", "supplier"]]) {
        await page.evaluate(path => {
          history.pushState(null, "", path + "?id=private-record");
          dispatchEvent(new PopStateEvent("popstate"));
        }, path);
        await expect.poll(names, { timeout: 10000 }).toContain("dashboard_to_" + group);
        assert.ok(names().includes("entered_" + group));
      }

      // Check the receiver separately from the sender, including the 30 minute boundary.
      const send = values => page.evaluate(({ values, metrics }) => {
        const frame = document.querySelector("iframe").contentWindow;
        for (const value of values) frame.postMessage(value, metrics);
      }, { values, metrics });
      await frame.evaluate(() => {
        for (const [origin, source] of [[location.origin, parent], ["https://qms.smartindustry.world", window]]) {
          dispatchEvent(new MessageEvent("message", { data: "fmea_created", origin, source }));
        }
      });
      await send(["/fmea/private-id", { token: "private" }, "/modules/planning", "/dashboard"]);
      await expect.poll(() => names().filter(n => n === "/dashboard").length).toBe(2);
      await frame.evaluate(() => { performance.now = () => 0; });
      await send(["/dashboard"]);
      await expect.poll(() => names().filter(n => n === "/dashboard").length).toBe(3);
      await frame.evaluate(() => { performance.now = () => 30 * 60_000; });
      await send(["/modules/planning", "/dashboard", "/login", "/modules/planning", "capa_created"]);
      await expect.poll(names).toContain("capa_created");
      assert.equal(names().filter(n => n === "entered_planning").length, 4);
      assert.equal(names().filter(n => n === "dashboard_to_planning").length, 1);
      assert.ok(!names().includes("fmea_created"));
      assert.equal(new Set(events.map(e => e.v)).size, 1);
      assert.ok(events.every(e => new URL(e.u).origin === metrics && (!e.p || e.n === "engagement")));
      assert.ok(!JSON.stringify(events).includes("private"));
    } else {
      assert.deepEqual(events, []);
    }
    assert.deepEqual(unexpected, []);
    assert.deepEqual(errors, []);
    console.log("Isolated analytics passed", mode);
  } finally {
    await ctx.close();
  }
}

const browser = await chromium.launch();
try {
  for (const mode of ["enabled", "blocked", "preview"]) await check(browser, mode);
} finally {
  await browser.close();
}
