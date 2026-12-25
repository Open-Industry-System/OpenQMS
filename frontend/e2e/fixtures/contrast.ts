import { installLayoutCheck } from "./layout";
import { expect, test as base, type Page } from "@playwright/test";

export { expect };
export type { APIResponse, BrowserContext, Locator, Page, Request, Response, TestInfo } from "@playwright/test";

declare global {
  interface Window {
    checkTextContrast: (root: Element, minimum?: number) => string[];
    reportUIIssues: (issues: string[]) => Promise<void>;
  }
}

// Runs in Chromium, including portals outside the application root.
function installContrastCheck() {
  function rgb(value: string) {
    return value.match(/[\d.]+/g)!.map(Number);
  }

  function luminance(color: number[]) {
    const [r, g, b] = color.map(channel => {
      const c = channel / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }

  function over([r, g, b, a = 1]: number[], bg: number[]) {
    return [r, g, b].map((c, i) => a * c + (1 - a) * bg[i]);
  }

  window.checkTextContrast = (root, minimum) => {
    const issues = new Set<string>();
    const cache = new Map<Element, number[] | null>();
    function background(el: Element): number[] | null {
      if (cache.has(el)) return cache.get(el)!;
      const style = getComputedStyle(el);
      if (style.backgroundImage !== "none" || !style.backgroundColor.startsWith("rgb")) return null;
      const color = rgb(style.backgroundColor);
      if (color.length === 3) {
        cache.set(el, color);
        return color;
      }
      const under = el.parentElement && background(el.parentElement);
      const result = under && over(color, under);
      cache.set(el, result);
      return result;
    }

    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const text = walker.currentNode;
      const el = text.parentElement;
      if (!text.textContent?.trim() || !(el instanceof HTMLElement)
          || !el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })
          || el.closest(':disabled, [aria-disabled="true"], [aria-hidden="true"]')) continue;
      const bg = background(el);
      const color = getComputedStyle(el).color;
      if (!bg || !color.startsWith("rgb")) continue;
      const light = luminance(bg);
      const ink = luminance(over(rgb(color), bg));
      const ratio = (Math.max(light, ink) + 0.05) / (Math.min(light, ink) + 0.05);
      // Catch washed-out light panels and nearly invisible dark text. Focused checks are stricter.
      if (ratio >= (minimum ?? (light > 0.35 ? 4.5 : 3))) continue;
      // A step can change foreground and background on different frames.
      // Check its final colors on transitionend instead of sampling an interpolation.
      let node: Element | null = el;
      while (node && !node.getAnimations().some(animation =>
        animation instanceof CSSTransition && ["color", "background-color"].includes(animation.transitionProperty)
      )) node = node.parentElement;
      if (node) continue;
      const target = el.closest("[data-e2e],button,[role=menuitem]") ?? el;
      const label = target.getAttribute("data-e2e") ?? target.classList[0] ?? target.tagName;
      issues.add(`${label}: ${color} on rgb(${bg.map(Math.round).join(", ")}) = ${ratio.toFixed(2)}:1`);
    }
    return [...issues];
  };

  // Coalesce synchronous changes and also check responses rendered after a click.
  let layoutTimer = 0;
  let timer = 0;
  function schedule() {
    clearTimeout(layoutTimer);
    layoutTimer = window.setTimeout(() => {
      const issues = window.checkLayout();
      if (issues.length) void window.reportUIIssues(issues);
    }, 360);
    if (timer) return;
    timer = window.setTimeout(() => {
      timer = 0;
      const issues = window.checkTextContrast(document.body);
      if (issues.length) void window.reportUIIssues(issues);
    }, 160);
  }
  window.addEventListener("resize", schedule);
  document.addEventListener("click", schedule, true);
  document.addEventListener("transitionend", schedule, true);
  document.addEventListener("animationend", schedule, true);
  new MutationObserver(schedule).observe(document, {
    subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["class", "style"],
  });
}

// The same test may open a second session for an approver or a viewer.
export const test = base.extend<{ watchContrast: (page: Page) => Promise<Page> }>({
  watchContrast: [async ({ page }, provide) => {
    const issues = new Set<string>();
    const record = (rows: string[]) => rows.forEach(row => issues.add(row));
    const pages: Page[] = [];
    const watch = async (page: Page) => {
      await page.exposeFunction("reportUIIssues", record);
      await page.addInitScript(installLayoutCheck);
      await page.addInitScript(installContrastCheck);
      pages.push(page);
      return page;
    };
    await watch(page);
    await provide(watch);
    for (const page of pages) {
      if (!page.isClosed() && page.url() !== "about:blank") {
        record(await page.evaluate(() => [...window.checkTextContrast(document.body), ...window.checkLayout()]));
      }
    }
    expect([...issues], "页面交互后发现文字对比度或布局问题").toEqual([]);
  }, { auto: true }],
});
