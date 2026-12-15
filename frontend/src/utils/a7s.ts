type EventArgs =
  | [name: "system_entry_clicked", props: { position: "nav" | "hero" }]
  | [name: "demo_clicked" | "login_succeeded" | "fmea_created" | "capa_created"];

declare global {
  interface Window {
    a7s?: (...args: EventArgs) => void;
  }
}

export function track(...args: EventArgs) {
  try {
    window.a7s?.(...args);
  } catch {
    // 统计脚本被拦截或执行失败时，继续原有业务流程。
  }
}
