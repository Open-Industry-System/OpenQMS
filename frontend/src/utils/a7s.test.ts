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

it("masks every dynamic route within the A7s limit of 32 patterns", () => {
  const html = new DOMParser().parseFromString(readFileSync("index.html", "utf8"), "text/html");
  const template = html.head.querySelector<HTMLTemplateElement>("#a7s-scripts")!;
  const tracker = template.content.querySelector("script[data-mask-paths]")!;
  const masks = tracker.getAttribute("data-mask-paths")!.split(",").map((path) => path.trim());
  expect(masks.length).toBeLessThanOrEqual(32);

  const routes = readFileSync("src/App.tsx", "utf8");
  const dynamicPaths = Array.from(routes.matchAll(/<Route\s+path="([^"]*:[^"]+)"/g), (match) => match[1]);
  expect(masks.sort()).toEqual(dynamicPaths.sort());
});
