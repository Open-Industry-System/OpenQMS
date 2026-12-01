import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { useDfmeaRules } from "./dfmeaRules";
import { calculateAP } from "./fmea";

function scores(interval: string) {
  const [first, last = first] = interval.split("-").map(Number);
  return Array.from({ length: last - first + 1 }, (_, index) => first + index);
}

function handbookCases() {
  const path = resolve(__dirname, "../../../docs/user-stories/US-E2E-02-fmea-lifecycle/dfmea-human-gates.feature");
  const feature = readFileSync(path, "utf8");
  const scenario = feature.split("Scenario Outline: DF-06 ")[1].split("Scenario")[0];
  const rows = scenario.matchAll(/\|\s*([\d-]+)\s*\|\s*([\d-]+)\s*\|\s*([HML]{4})\s*\|/g);
  const cases = [];
  const seen = new Set<string>();
  for (const [, severity, occurrence, priorities] of rows) {
    for (const s of scores(severity)) {
      for (const o of scores(occurrence)) {
        for (const [column, interval] of ["1", "2-4", "5-6", "7-10"].entries()) {
          for (const d of scores(interval)) {
            const key = [s, o, d].join("/");
            if (s < 1 || s > 10 || o < 1 || o > 10 || seen.has(key)) {
              throw Error(`DF-06 参考表有越界或重复组合 ${key}`);
            }
            seen.add(key);
            cases.push({ s, o, d, expected: priorities[column] });
          }
        }
      }
    }
  }
  expect(cases).toHaveLength(1000);
  return cases;
}

describe("DF-06 初评和复评的 AP 按手册查表", () => {
  it("逐组核对向导初评的 AP", () => {
    const { result } = renderHook(() => useDfmeaRules());
    const differences = [];
    for (const { s, o, d, expected } of handbookCases()) {
      const { ap } = result.current.analyzeRisk(s, o, d);
      if (ap !== expected) differences.push(`${s}/${o}/${d}: 期望 ${expected}，实际 ${ap}`);
    }
    expect(differences).toEqual([]);
  });

  it("逐组核对优化步骤使用的复评 AP 函数", () => {
    const differences = [];
    for (const { s, o, d, expected } of handbookCases()) {
      const ap = calculateAP(s, o, d);
      if (ap !== expected) differences.push(`${s}/${o}/${d}: 期望 ${expected}，实际 ${ap}`);
    }
    expect(differences).toEqual([]);
  });
});

it("DF-18 向导对所有有效评分返回 S × O × D", () => {
  const { result } = renderHook(() => useDfmeaRules());
  for (const { s, o, d } of handbookCases()) {
    expect(result.current.analyzeRisk(s, o, d).rpn, `${s}/${o}/${d}`).toBe(s * o * d);
  }
});
