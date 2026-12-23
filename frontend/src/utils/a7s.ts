type EventArgs =
  | [name: "system_entry_clicked", props: { position: "nav" | "hero" }]
  | [name: "demo_clicked" | "login_succeeded" | "fmea_created" | "capa_created"];

const CAMPAIGN_VALUE = /^[a-z0-9_]{1,64}$/;

declare global {
  interface Window {
    a7s?: (...args: EventArgs) => void;
  }
}

export function a7sLoginPath(landingParams: URLSearchParams, demo = false) {
  const loginParams = new URLSearchParams();
  if (demo) loginParams.set("demo", "viewer");

  // Keep the campaign available if the visitor clicks through before A7s loads.
  for (const key of ["utm_source", "utm_medium", "utm_campaign"]) {
    const value = landingParams.get(key);
    if (value && CAMPAIGN_VALUE.test(value)) loginParams.set(key, value);
  }

  const query = loginParams.toString();
  return query ? `/login?${query}` : "/login";
}

export function track(...args: EventArgs) {
  try {
    window.a7s?.(...args);
  } catch {
    // 统计脚本被拦截或执行失败时，继续原有业务流程。
  }
}
