// Only link to controlled evidence routes or explicitly configured HTTPS origins.
// Do not let the browser normalise whitespace, authority escapes or traversal.
export function evidenceUrl(
  value: string | null | undefined,
  origins: string = import.meta.env.VITE_PPAP_EVIDENCE_ALLOWED_ORIGINS ?? "",
): string | null {
  if (!value || value.length > 500 || /[\s\p{C}\\%?#]/u.test(value)) return null;
  const relative = /^\/(controlled|evidence|pv42)\//.test(value);
  const absolute = /^https:\/\/([a-z0-9.-]+(?::[0-9]{1,5})?)\//i.exec(value);
  if (!relative && !absolute) return null;
  const path = absolute ? value.slice(absolute[0].length - 1) : value;
  if (path.split("/").slice(1).some((part) => !part || part === "." || part === "..")) return null;
  if (relative) return value;
  try {
    const url = new URL(value);
    const origin = "https://" + absolute![1].toLowerCase();
    return url.origin === origin && origins.split(",").some((item) => item.trim().toLowerCase() === origin)
      ? url.href : null;
  } catch {
    return null;
  }
}
