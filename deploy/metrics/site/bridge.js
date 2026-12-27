(() => {
  "use strict";

  const appOrigin = "https://qms.smartindustry.world";
  if (location.href !== "https://metrics.smartindustry.world/" ||
      window === parent || parent !== top) return;

  // Revalidate the entire protocol here. No free-form paths, URLs or visitor properties.
  const campaigns = new Set([
    "github/about/openqms_demo",
    "github/readme_cn/openqms_demo",
    "github/readme_en/openqms_demo",
    "wechat/friend/openqms_demo",
    "wechat/group/openqms_demo",
    "wechat/moments/openqms_demo",
    "feishu/share/openqms_demo",
    "openqms/share/openqms_demo",
    "openqms_team/share/openqms_demo",
    "partner/referral/openqms_demo",
    "community/social/openqms_demo",
    "internal_qa/internal/openqms_demo_qa",
  ]);
  const referrers = new Set([
    "github.com", "www.google.com", "www.bing.com", "www.baidu.com",
    "chatgpt.com", "t.co", "www.google.com.hk", "www.linkedin.com", "www.reddit.com",
  ]);
  const modules = new Map([
    ["/modules/planning", "planning"],
    ["/modules/shopfloor", "shopfloor"],
    ["/modules/customer", "customer"],
    ["/modules/supplier", "supplier"],
  ]);
  let dashboardUntil = 0;
  const visited = new Set();

  let campaign = "";
  let referrer;
  let path;
  let pending;
  let homeMeasured = false;

  // The pinned tracker calls its filter synchronously. Drop the iframe's own pageview
  // and any implicit events. Build the payload exclusively from approved messages.
  window.filterOpenQmsEvent = ({ name }) => pending?.name === name ? pending : null;

  function send(name, props) {
    const query = path === "/" || path === "/login" ? campaign : "";
    pending = { name, url: location.origin + path + query, referrer, props };
    try {
      window.a7s(name);
    } finally {
      pending = undefined;
    }
  }

  function pageview(page) {
    path = page;
    homeMeasured = false;
    const module = modules.get(page);
    if (!module) {
      // Each dashboard view starts a new 30-minute window. Home and login close it.
      dashboardUntil = page === "/dashboard" ? performance.now() + 30 * 60_000 : 0;
      visited.clear();
    }
    send("pageview");
    if (!module) return;
    send("entered_" + module);
    if (performance.now() < dashboardUntil && !visited.has(module)) {
      visited.add(module);
      send("dashboard_to_" + module);
    }
  }

  function receive({ source, origin, data }) {
    if (source !== parent || origin !== appOrigin || typeof data !== "string" || data.length > 80) return;

    if (!path && !campaign && data.startsWith("campaign:")) {
      const key = data.slice("campaign:".length);
      if (!campaigns.has(key)) return;
      const [utm_source, utm_medium, utm_campaign] = key.split("/");
      campaign = "?" + new URLSearchParams({ utm_source, utm_medium, utm_campaign });
    } else if (!path && !referrer && data.startsWith("referrer:")) {
      const host = data.slice("referrer:".length);
      if (referrers.has(host)) referrer = "https://" + host;
    } else if (["/", "/login", "/dashboard"].includes(data) || modules.has(data)) {
      pageview(data);
    } else if (path === "/" && !homeMeasured && /^home:[0-9]{1,4}:[0-4]$/.test(data)) {
      const [, seconds, depth] = data.split(":").map(Number);
      if (seconds > 1800) return;
      homeMeasured = true;
      send("engagement", { engagement_time_ms: seconds * 1000, scroll_depth: depth * 25 });
    } else if (path && ["demo_clicked", "login_succeeded", "fmea_created", "capa_created"].includes(data)) {
      if (data === "login_succeeded") {
        dashboardUntil = 0;
        visited.clear();
      }
      send(data);
    } else if (path && ["system_entry_clicked:nav", "system_entry_clicked:hero"].includes(data)) {
      send("system_entry_clicked", { position: data.split(":")[1] });
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    if (!window.a7s?.ready) return;
    window.addEventListener("message", receive);
    parent.postMessage("openqms:ready", appOrigin);
  });
})();
