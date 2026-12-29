import { describe, expect, it } from "vitest";
import { getFMEAConflict } from "./fmeaError";

describe("FMEA version conflicts", () => {
  it("preserves version zero and metadata in serialized conflicts", () => {
    const conflict = { latest_lock_version: 0, saved_by: "operator", saved_at: null };
    expect(getFMEAConflict(JSON.stringify({ conflict }))).toEqual(conflict);
  });

  it("does not invent an override version for malformed responses", () => {
    for (const detail of [null, "{broken", {}, { conflict: {} }, [{ msg: "invalid" }]]) {
      expect(getFMEAConflict(detail)).toBeNull();
    }
    for (const version of ["7", -1, 1.5, null, Number.MAX_SAFE_INTEGER + 1]) {
      expect(getFMEAConflict({ conflict: { latest_lock_version: version } })).toBeNull();
    }
  });
});
