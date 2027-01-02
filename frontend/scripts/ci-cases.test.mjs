import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

// Use the workflow's actual inline program. Manual recovery must also work
// when the revision under test predates the comparison tools.
const workflow = readFileSync(new URL("../../.github/workflows/frontend.yml", import.meta.url), "utf8");
const summary = workflow.match(/node - "\$report" <<'JS'\n([\s\S]+?)\n +JS\n/)?.[1];
if (!summary) throw new Error("Missing the inline Vitest summary in frontend.yml");

/** @typedef {[string, string, string?]} TestCase */
/** @param {TestCase[]} cases */
function run(cases, expected = cases.length) {
  const cwd = mkdtempSync(join(tmpdir(), "konro-vitest-"));
  try {
    const testResults = cases.map(([file, fullName, status = "passed"]) => ({
      name: join(cwd, file), assertionResults: [{ fullName, status }],
    }));
    writeFileSync(join(cwd, "report"), JSON.stringify({
      numPassedTests: cases.length, numTotalTests: expected, testResults,
    }));
    return spawnSync(process.execPath, ["-", "report"], {
      cwd, env: {}, input: summary, encoding: "utf8", timeout: 5000,
    });
  } finally {
    rmSync(cwd, { force: true, recursive: true });
  }
}

/** @type {TestCase} */
const one = ["one.test.ts", "synthetic example"];
/** @type {TestCase} */
const two = ["two.test.ts", "synthetic example"];

describe("CI test fingerprints", () => {
  it("ignores order and checkout roots, preserving file, name and duplicate count", () => {
    /** @param {TestCase[]} cases */
    function digest(cases) {
      const { status, stdout } = run(cases);
      expect(status).toBe(0);
      expect(stdout).toMatch(/^ci-cases sha256=[0-9a-f]{64}\n$/);
      return stdout;
    }
    const original = digest([one, two]);
    expect(digest([two, one])).toBe(original);
    expect(digest([one, one])).not.toBe(original);
    expect(digest([one, two, two])).not.toBe(original);
    expect(digest([one, [two[0], "changed"]])).not.toBe(original);
  });

  it.each(["pending", "skipped", "failed", "todo"])("rejects a %s test", (status) => {
    const result = run([one, [two[0], two[1], status]]);
    expect(result.status).toBe(1);
    expect(result.stdout).toBe("");
  });

  it("rejects empty or incomplete reports", () => {
    expect(run([]).status).toBe(1);
    expect(run([one], 2).status).toBe(1);
  });
});
