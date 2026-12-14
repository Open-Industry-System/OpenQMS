import { readFileSync } from "node:fs";
import { expect, it } from "vitest";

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
