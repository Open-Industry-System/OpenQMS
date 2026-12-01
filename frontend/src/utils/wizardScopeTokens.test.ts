import { describe, it, expect } from "vitest";
import { parseScopeTokens, stringifyScopeTokens } from "./wizardScopeTokens";

describe("parseScopeTokens", () => {
  it("splits on 、", () => {
    expect(parseScopeTokens("Boundary diagram、P-diagram、Interface matrix")).toEqual(["Boundary diagram", "P-diagram", "Interface matrix"]);
  });
  it("splits on ASCII and fullwidth , ; ，；", () => {
    expect(parseScopeTokens("a,b；c，d;e")).toEqual(["a", "b", "c", "d", "e"]);
  });
  it("trims tokens", () => {
    expect(parseScopeTokens(" Boundary diagram 、 P-diagram ")).toEqual(["Boundary diagram", "P-diagram"]);
  });
  it("dedupes preserving first-seen order", () => {
    expect(parseScopeTokens("Boundary diagram、P-diagram、Boundary diagram")).toEqual(["Boundary diagram", "P-diagram"]);
  });
  it("returns [] for empty/whitespace/null/undefined", () => {
    expect(parseScopeTokens("")).toEqual([]);
    expect(parseScopeTokens("   ")).toEqual([]);
    expect(parseScopeTokens(null)).toEqual([]);
    expect(parseScopeTokens(undefined)).toEqual([]);
  });
  it("returns a single value as one-element array", () => {
    expect(parseScopeTokens("FMEATemplate")).toEqual(["FMEATemplate"]);
  });
});

describe("stringifyScopeTokens", () => {
  it("joins with 、", () => {
    expect(stringifyScopeTokens(["Boundary diagram", "P-diagram"])).toBe("Boundary diagram、P-diagram");
  });
  it("returns '' for empty/null/undefined", () => {
    expect(stringifyScopeTokens([])).toBe("");
    expect(stringifyScopeTokens(null)).toBe("");
    expect(stringifyScopeTokens(undefined)).toBe("");
  });
  it("trims and drops empty tokens", () => {
    expect(stringifyScopeTokens([" Boundary diagram ", "", "P-diagram"])).toBe("Boundary diagram、P-diagram");
  });
  it("dedupes preserving first-seen order", () => {
    expect(stringifyScopeTokens(["Boundary diagram", "P-diagram", "Boundary diagram"])).toBe("Boundary diagram、P-diagram");
  });
  it("round-trips via parse", () => {
    const s = "Boundary diagram、P-diagram、Interface matrix";
    expect(stringifyScopeTokens(parseScopeTokens(s))).toBe(s);
  });
});
