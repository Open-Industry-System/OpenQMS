// @vitest-environment-options {"url":"https://qms.smartindustry.world/","referrer":"https://github.com/private?token=secret"}
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { startAnalytics, track, trackPage } from "./a7s";

const metrics = "https://metrics.smartindustry.world";
let stop: (() => void) | undefined;

beforeEach(() => {
  vi.stubEnv("PROD", true);
  vi.stubEnv("VITE_A7S_ENABLED", "true");
  vi.stubEnv("VITE_PUBLIC_DEMO_ENABLED", "true");
  vi.stubEnv("VITE_PUBLIC_DEMO_USERNAME", "viewer");
  vi.stubEnv("VITE_PUBLIC_DEMO_PASSWORD", "demo-fixture");
  history.replaceState(null, "", "/");
});

afterEach(() => {
  stop?.();
  stop = undefined;
  localStorage.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

function connect() {
  stop = startAnalytics();
  const frame = document.querySelector("iframe")!;
  expect(frame).toBeInTheDocument();
  const post = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
  function signal(origin = metrics, source = frame.contentWindow, data = "openqms:ready") {
    window.dispatchEvent(new MessageEvent("message", { origin, source, data }));
  }
  return { frame, post, signal };
}

it("waits for the exact frame and origin, then sends only fixed tokens in order", () => {
  history.replaceState(null, "", "/?utm_source=github&utm_medium=about&utm_campaign=openqms_demo&token=private#hidden");
  const { frame, post, signal } = connect();
  expect(frame.src).toBe(metrics + "/");
  expect(frame.referrerPolicy).toBe("no-referrer");
  expect(frame.getAttribute("sandbox")).toBe("allow-scripts allow-same-origin");
  trackPage("/");
  trackPage("/");
  track("system_entry_clicked", { position: "hero" });
  trackPage("/login");
  signal(metrics + ".invalid");
  signal(metrics, window);
  signal(metrics, frame.contentWindow, "other");
  expect(post).not.toHaveBeenCalled();
  signal();
  signal();
  track("login_succeeded");
  trackPage("dashboard");
  trackPage("fmea");
  trackPage("planning");
  trackPage("msa");
  trackPage("capa");
  trackPage("supplier_risk");
  trackPage("iqc");
  trackPage("user_mgmt");
  trackPage("scar");
  expect(post.mock.calls).toEqual([
    "campaign:github/about/openqms_demo", "referrer:github.com", "/", "system_entry_clicked:hero",
    "/login", "login_succeeded", "/dashboard", "/modules/planning", "/modules/shopfloor",
    "/modules/customer", "/modules/supplier", "/modules/supplier",
  ].map(message => [message, metrics]));
});

it("drops arbitrary campaign values, unknown referrers and private routes", () => {
  vi.spyOn(document, "referrer", "get").mockReturnValue("https://github.com.invalid/person");
  history.replaceState(null, "", "/fmea/private?utm_source=person&utm_medium=about&utm_campaign=openqms_demo");
  const { post, signal } = connect();
  signal();
  trackPage("erp");
  trackPage("group");
  trackPage(null);
  track("demo_clicked");
  expect(post.mock.calls).toEqual([["demo_clicked", metrics]]);
  localStorage.setItem("a7s_ignore", "true");
  track("login_succeeded");
  expect(post).toHaveBeenCalledOnce();
  expect(document.querySelector("iframe")).toBeNull();
});

it("drops buffered events when the frame never becomes ready", () => {
  vi.useFakeTimers();
  const { post, signal } = connect();
  trackPage("/");
  vi.advanceTimersByTime(10000);
  signal();
  trackPage("/login");
  expect(post).not.toHaveBeenCalled();
  expect(document.querySelector("iframe")).toBeNull();
});

it("limits buffered events and isolates posting failures", () => {
  const { post, signal } = connect();
  for (let i = 0; i < 100; i++) track("demo_clicked");
  signal();
  expect(post).toHaveBeenCalledTimes(32);
  post.mockImplementation(() => { throw new Error("blocked"); });
  expect(() => track("login_succeeded")).not.toThrow();
  expect(document.querySelector("iframe")).toBeNull();
});

it.each([
  () => vi.stubEnv("VITE_A7S_ENABLED", undefined),
  () => vi.stubEnv("PROD", false),
  () => vi.stubEnv("VITE_PUBLIC_DEMO_ENABLED", "false"),
  () => vi.stubGlobal("location", new URL("https://test-openqms.smartindustry.world")),
  () => vi.stubGlobal("navigator", { doNotTrack: "1" }),
  () => vi.stubGlobal("navigator", { globalPrivacyControl: true }),
  () => localStorage.setItem("a7s_ignore", "true"),
  () => vi.spyOn(localStorage, "getItem").mockImplementation(() => { throw new Error("unavailable"); }),
])("stays disabled outside the opted-in public demo (%#)", disable => {
  disable();
  stop = startAnalytics();
  expect(document.querySelector("iframe")).toBeNull();
});

it("reports only a bounded summary of the public homepage's first visible interval", () => {
  const { post, signal } = connect();
  signal();
  vi.spyOn(performance, "now").mockReturnValue(0);
  vi.spyOn(document.documentElement, "scrollHeight", "get").mockReturnValue(2000);
  vi.stubGlobal("innerHeight", 500);
  trackPage("/");
  vi.stubGlobal("scrollY", 820);
  window.dispatchEvent(new Event("scroll"));
  vi.mocked(performance.now).mockReturnValue(5290);
  vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  document.dispatchEvent(new Event("visibilitychange"));
  trackPage("/login");
  window.dispatchEvent(new Event("scroll"));
  window.dispatchEvent(new Event("pagehide"));
  expect(post.mock.calls.map(([message]) => message)).toEqual(["referrer:github.com", "/", "home:5:2", "/login"]);
});
