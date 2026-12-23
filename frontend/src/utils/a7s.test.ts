import { readFileSync } from "node:fs";
import { expect, it } from "vitest";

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
