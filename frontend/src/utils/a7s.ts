import { getPublicDemoConfig } from "../config/publicDemo";
import type { ModuleKey } from "../hooks/usePermission";

type EventArgs =
  | [name: "system_entry_clicked", props: { position: "nav" | "hero" }]
  | [name: "demo_clicked" | "login_succeeded" | "fmea_created" | "capa_created"];

const CAMPAIGN_VALUE = /^[a-z0-9_]{1,64}$/;

// Keep campaign tags in the pre-login URL only, without storing them across visits.
function campaignPath(path: "/" | "/login", landingParams: URLSearchParams, demo = false) {
  const params = new URLSearchParams();
  if (demo) params.set("demo", "viewer");
  for (const key of ["utm_source", "utm_medium", "utm_campaign"]) {
    const value = landingParams.get(key);
    if (value && CAMPAIGN_VALUE.test(value)) params.set(key, value);
  }

  const query = params.toString();
  return query ? `${path}?${query}` : path;
}

export function a7sHomePath(landingParams: URLSearchParams) {
  return campaignPath("/", landingParams);
}

export function a7sLoginPath(landingParams: URLSearchParams, demo = false) {
  return campaignPath("/login", landingParams, demo);
}

const METRICS_ORIGIN = "https://metrics.smartindustry.world";
const CAMPAIGNS = new Set([
  "github/about/openqms_demo", "github/readme_cn/openqms_demo", "github/readme_en/openqms_demo",
  "wechat/friend/openqms_demo", "wechat/group/openqms_demo", "wechat/moments/openqms_demo",
  "feishu/share/openqms_demo", "openqms/share/openqms_demo", "openqms_team/share/openqms_demo",
  "partner/referral/openqms_demo", "community/social/openqms_demo", "internal_qa/internal/openqms_demo_qa",
]);
const REFERRERS = new Set([
  "github.com", "www.google.com", "www.bing.com", "www.baidu.com", "chatgpt.com",
  "t.co", "www.google.com.hk", "www.linkedin.com", "www.reddit.com",
]);

// Never send raw route names, record IDs, free-form campaign values or referrer paths.
const PAGES: Partial<Record<ModuleKey | "/" | "/login", string>> = {
  "/": "/", "/login": "/login", dashboard: "/dashboard",
  fmea: "/modules/planning", planning: "/modules/planning", ppap: "/modules/planning",
  special_characteristic: "/modules/planning", knowledge_graph: "/modules/planning",
  spc: "/modules/shopfloor", msa: "/modules/shopfloor", quality_goal: "/modules/shopfloor",
  audit: "/modules/shopfloor", management_review: "/modules/shopfloor",
  customer_quality: "/modules/customer", customer_audit: "/modules/customer", capa: "/modules/customer",
  supplier: "/modules/supplier", supplier_risk: "/modules/supplier", supply_chain_risk_map: "/modules/supplier",
  iqc: "/modules/supplier", scar: "/modules/supplier",
};

function optedOut() {
  return navigator.doNotTrack === "1"
    || ("globalPrivacyControl" in navigator && navigator.globalPrivacyControl === true)
    || localStorage.getItem("a7s_ignore") === "true";
}

function attribution() {
  const tags: string[] = [];
  const params = new URLSearchParams(location.search);
  const campaign = ["utm_source", "utm_medium", "utm_campaign"].map(key => params.get(key)).join("/");
  if (CAMPAIGNS.has(campaign)) tags.push("campaign:" + campaign);
  if (document.referrer) {
    const ref = new URL(document.referrer);
    if (ref.protocol === "https:" && REFERRERS.has(ref.host)) tags.push("referrer:" + ref.host);
  }
  return tags;
}

let send: ((message: string) => void) | undefined;
let lastPage: string | undefined;
let endHome: (() => void) | undefined;

// The frame cannot observe the host's scroll position. Measure only the first
// visible interval on the public home page, never input or business screens.
function measureHome() {
  let started: number | undefined;
  let depth = 0;
  function sample() {
    if (location.pathname !== "/" || document.hidden) return;
    started ??= performance.now();
    const height = document.documentElement.scrollHeight;
    if (height) depth = Math.max(depth, Math.min(4, Math.floor(4 * (scrollY + innerHeight) / height)));
  }
  function visibility() {
    if (document.hidden) finish();
    else sample();
  }
  function finish() {
    endHome = undefined;
    window.removeEventListener("scroll", sample);
    window.removeEventListener("pagehide", finish);
    document.removeEventListener("visibilitychange", visibility);
    if (started === undefined) return;
    const seconds = Math.min(1800, Math.floor((performance.now() - started) / 1000));
    if (seconds || depth) send?.(`home:${seconds}:${depth}`);
  }
  sample();
  window.addEventListener("scroll", sample, { passive: true });
  window.addEventListener("pagehide", finish);
  document.addEventListener("visibilitychange", visibility);
  return finish;
}

// The frame has its own origin, storage and script policy. The only accepted reply is readiness.
export function startAnalytics() {
  try {
    if (send || !import.meta.env.PROD || import.meta.env.VITE_A7S_ENABLED !== "true"
      || location.origin !== "https://qms.smartindustry.world" || window.top !== window
      || !getPublicDemoConfig() || optedOut()) return;

    const queue = attribution();
    const frame = document.createElement("iframe");
    frame.setAttribute("sandbox", "allow-scripts allow-same-origin");
    frame.referrerPolicy = "no-referrer";
    frame.inert = true;
    frame.tabIndex = -1;
    frame.setAttribute("aria-hidden", "true");
    frame.style.cssText = "position:fixed;top:0;left:0;width:100%;height:1px;visibility:hidden;pointer-events:none;border:0";
    frame.src = METRICS_ORIGIN + "/";
    let ready = false;
    const timeout = window.setTimeout(stop, 10000);

    function stop() {
      window.clearTimeout(timeout);
      window.removeEventListener("message", onMessage);
      window.removeEventListener("storage", onStorage);
      queue.length = 0;
      send = undefined;
      endHome?.();
      lastPage = undefined;
      frame.remove();
    }
    function onStorage(event: StorageEvent) {
      if (event.key === "a7s_ignore" && event.newValue === "true") stop();
    }
    function onMessage(event: MessageEvent) {
      if (event.origin !== METRICS_ORIGIN || !event.source || event.source !== frame.contentWindow
        || event.data !== "openqms:ready") return;
      window.clearTimeout(timeout);
      window.removeEventListener("message", onMessage);
      ready = true;
      for (const message of queue.splice(0)) send?.(message);
    }

    send = message => {
      try {
        if (optedOut()) return stop();
        if (ready) frame.contentWindow?.postMessage(message, METRICS_ORIGIN);
        else if (queue.length < 32) queue.push(message);
      } catch {
        stop();
      }
    };
    window.addEventListener("message", onMessage);
    window.addEventListener("storage", onStorage);
    document.body.append(frame);
    return stop;
  } catch {
    // Storage or frame creation can be blocked. Login and navigation must still work.
  }
}

export function trackPage(page: ModuleKey | "/" | "/login" | null) {
  if (!send) return;
  const next = page === null ? undefined : PAGES[page];
  if (next === lastPage) return;
  endHome?.();
  lastPage = next;
  if (next === "/") endHome = measureHome();
  if (next) send?.(next);
}

export function track(...[name, props]: EventArgs) {
  if (name === "system_entry_clicked") {
    if (props?.position === "nav" || props?.position === "hero") send?.("system_entry_clicked:" + props.position);
  } else if (name === "demo_clicked" || name === "login_succeeded" || name === "fmea_created" || name === "capa_created") {
    send?.(name);
  }
}
