import { describe, expect, it } from "vitest";
import { safeHref } from "./safeUrl";

describe("safeHref", () => {
  it("keeps http(s) and relative URLs", () => {
    expect(safeHref("https://example.com/a.pdf")).toBe("https://example.com/a.pdf");
    expect(safeHref("http://intranet/doc")).toBe("http://intranet/doc");
    expect(safeHref("/files/a.pdf")).toBe("/files/a.pdf");
  });

  it("blocks script and data URLs", () => {
    expect(safeHref("javascript:alert(1)")).toBeUndefined();
    expect(safeHref(" JavaScript:alert(1)")).toBeUndefined();
    expect(safeHref("data:text/html,<script>alert(1)</script>")).toBeUndefined();
    expect(safeHref("")).toBeUndefined();
    expect(safeHref(null)).toBeUndefined();
  });
});
