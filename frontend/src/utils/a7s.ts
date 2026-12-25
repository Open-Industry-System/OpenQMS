type EventArgs =
  | [name: "system_entry_clicked", props: { position: "nav" | "hero" }]
  | [name: "demo_clicked" | "login_succeeded" | "fmea_created" | "capa_created"];

const CAMPAIGN_VALUE = /^[a-z0-9_]{1,64}$/;

declare global {
  interface Window {
    a7s?: (...args: EventArgs) => void;
  }
}

// Keep attribution in the pre-login URL only, including when A7s loads after a redirect.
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

export function track(...args: EventArgs) {
  try {
    window.a7s?.(...args);
  } catch {
    // 统计脚本被拦截或执行失败时，继续原有业务流程。
  }
}
