import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { a7sLoginPath } from "./a7s";

it("carries only the homepage campaign tags to either login entry", () => {
  const landing = new URLSearchParams({
    utm_source: "community",
    utm_medium: "social",
    utm_campaign: "openqms_demo",
    email: "ignored@example.test",
    next: "/admin",
    demo: "unexpected",
  });
  const campaign = "utm_source=community&utm_medium=social&utm_campaign=openqms_demo";
  expect(a7sLoginPath(landing)).toBe(`/login?${campaign}`);
  expect(a7sLoginPath(landing, true)).toBe(`/login?demo=viewer&${campaign}`);
  expect(a7sLoginPath(new URLSearchParams())).toBe("/login");

  const invalidCampaign = new URLSearchParams({
    utm_source: "ignored@example.test",
    utm_medium: "a".repeat(65),
    utm_campaign: "openqms_demo",
  });
  expect(a7sLoginPath(invalidCampaign)).toBe("/login?utm_campaign=openqms_demo");
});

it("preserves public search and sharing metadata in the static document", () => {
  const html = new DOMParser().parseFromString(readFileSync("index.html", "utf8"), "text/html");
  expect(html.title).toContain("OpenQMS");
  expect(html.querySelector('meta[name="description"]')?.getAttribute("content")).toContain("OpenQMS");
  expect(html.querySelector('meta[property="og:title"]')?.getAttribute("content")).toBe(html.title);
  expect(html.querySelector('meta[property="og:description"]')?.getAttribute("content")).toContain("OpenQMS");
  expect(html.querySelector('meta[property="og:type"]')?.getAttribute("content")).toBe("website");
});

it("boots the application using only its own script, with no embedded third-party loader", () => {
  const source = readFileSync("index.html", "utf8");
  const html = new DOMParser().parseFromString(source, "text/html");
  expect(source).not.toContain("a7s.ai");
  expect([...html.querySelectorAll("script")].map(script => script.getAttribute("src"))).toEqual(["/src/main.tsx"]);
  expect(html.querySelector("script")?.textContent).toBe("");
});

it.each(["Caddyfile", "production-edge-Caddyfile"])("limits script execution to same-origin assets in %s", file => {
  const config = readFileSync("../deploy/" + file, "utf8");
  expect(config).toContain('Content-Security-Policy "script-src \'self\'; script-src-attr \'none\'; object-src \'none\'; base-uri \'none\';');
});
