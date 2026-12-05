import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it } from "vitest";
import { calculateAP } from "./fmea";

function expandRatings(cell: string) {
  const [first, last = first] = cell.split("-").map(Number);
  return Array.from({ length: last - first + 1 }, (_, index) => first + index);
}

it("PF-06 初评与复评共用的 AP 计算符合手册全部 1000 个三元组", () => {
  const handbookPath = resolve(__dirname, "../../../docs/user-stories/US-E2E-02-fmea-lifecycle/dfmea-human-gates.feature");
  const handbook = readFileSync(handbookPath, "utf8");
  const [, referenceTable] = handbook.split("Scenario Outline: DF-06 ");
  const entries = referenceTable.split("Scenario ")[0].matchAll(/\|\s*([\d-]+)\s*\|\s*([\d-]+)\s*\|\s*([HML]{4})\s*\|/g);
  const detectionGroups = ["1", "2-4", "5-6", "7-10"];
  const checked = new Set<string>();
  const differences: string[] = [];

  for (const [, severity, occurrence, expected] of entries) {
    for (const s of expandRatings(severity)) {
      for (const o of expandRatings(occurrence)) {
        for (const [group, priority] of [...expected].entries()) {
          for (const d of expandRatings(detectionGroups[group])) {
            const scores = `${s}/${o}/${d}`;
            expect(Math.min(s, o, d)).toBeGreaterThanOrEqual(1);
            expect(Math.max(s, o, d)).toBeLessThanOrEqual(10);
            expect(checked.has(scores), `参考表重复评分 ${scores}`).toBe(false);
            checked.add(scores);
            const actual = calculateAP(s, o, d);
            if (actual !== priority) differences.push(`${scores}: 期望 ${priority}，实际 ${actual}`);
          }
        }
      }
    }
  }
  expect(checked.size).toBe(1000);
  expect(differences).toEqual([]);
});

it.each([
  { dimension: "S", ratings: [0, 4, 5] },
  { dimension: "O", ratings: [8, 11, 5] },
  { dimension: "D", ratings: [8, 4, 2.5] },
] as const)("PF-05 非法 $dimension 评分不能给出有效 AP", ({ ratings }) => {
  const [s, o, d] = ratings;
  expect(calculateAP(s, o, d)).toBe("");
});
