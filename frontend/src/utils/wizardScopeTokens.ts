/**
 * DFMEA DFMEA wizard 5T tools/trends field token serialisation.
 * Stored as a string separated by 、 (ideographic comma); in memory a string[] for antd Select mode="tags" usage.
 * Both directions trim, drop empty values and deduplicate (keeping first occurrence order), avoiding duplicate tags from manual input + chip toggle + AI chip.
 */

const SEPARATOR = "、";
const SPLIT_RE = /[、,;，；]/;

/** string separated by 、,;，； -> string[] without empties/duplicates, order preserved. */
export function parseScopeTokens(s: string | null | undefined): string[] {
  if (!s) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of s.split(SPLIT_RE)) {
    const tok = raw.trim();
    if (!tok || seen.has(tok)) continue;
    seen.add(tok);
    out.push(tok);
  }
  return out;
}

/** string[] → string separated by 、 (likewise trimmed, empties dropped, deduplicated in order). */
export function stringifyScopeTokens(arr: string[] | null | undefined): string {
  if (!arr || arr.length === 0) return "";
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of arr) {
    const tok = raw.trim();
    if (!tok || seen.has(tok)) continue;
    seen.add(tok);
    out.push(tok);
  }
  return out.join(SEPARATOR);
}
