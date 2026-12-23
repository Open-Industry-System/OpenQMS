import { describe, expect, it } from "vitest";
import { evidenceUrl } from "./evidenceUrl";

describe("PPAP evidence links", () => {
  const origin = "https://files.example.test";

  it.each([
    "javascript:alert(1)", "java\nscript:alert(1)", "data:text/plain,x", "//host/file",
    "/\\host/path", "http://files.example.test/a", "https://files.example.test@host/a",
    "https://@files.example.test/a", "https://files.example.test.other/a", origin + ":8443/a",
    "/controlled/../admin", "/evidence/%2e%2e/admin", "/api/admin", "/controlled/\u0000a",
  ])("keeps untrusted or malformed links inert (%s)", (input) => {
    expect(evidenceUrl(input, origin)).toBeNull();
  });

  it("requires an exact configured origin and keeps controlled relative paths", () => {
    expect(evidenceUrl(origin + "/doc", "")).toBeNull();
    expect(evidenceUrl(origin + "/doc", origin)).toBe(origin + "/doc");
    expect(evidenceUrl("/controlled/ppap/尺寸.pdf")).toBe("/controlled/ppap/尺寸.pdf");
  });
});
