import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { gzipSync } from "node:zlib";
import { afterEach, describe, expect, it } from "vitest";
import { checkBrand, oldNames } from "./check-brand.mjs";

describe("oldNames", () => {
  it("finds the old name in every spelling", () => {
    for (const text of ["Act-CI", "Can't reach Act CI", "act-ci:new-build", "actci", "window.__actCiEarlyReads", "ActCI", "ACT_CI_PORT", "X-Act-CI-Build"]) {
      expect(oldNames(text), text).toHaveLength(1);
    }
  });

  it("ignores longer words and Konro", () => {
    expect(oldNames("react circle, exact city, enactCity, Konro, compact-cinema")).toEqual([]);
  });

  it("allows only the kept names, exactly", () => {
    expect(oldNames("build .act-ci/runner.Dockerfile, with the `.act-ci` folder")).toEqual([]);
    expect(oldNames("<!-- src/act_ci/omakase_assets.py -->")).toEqual([]);
    expect(oldNames("act-ci/runner.Dockerfile")).toHaveLength(1);
    expect(oldNames("act_ci/omakase_assets.py")).toHaveLength(1);
  });
});

describe("checkBrand", () => {
  /** @type {string | undefined} */
  let dir;
  afterEach(() => {
    if (dir) rmSync(dir, { recursive: true, force: true });
  });

  it("reports each file that says Act-CI, gzipped copies included", () => {
    dir = mkdtempSync(join(tmpdir(), "konro-brand-"));
    mkdirSync(join(dir, "assets"));
    writeFileSync(join(dir, "index.html"), "<title>Konro</title>");
    writeFileSync(join(dir, "assets", "a.js"), 'x="Konro";y=".act-ci"');
    expect(checkBrand(dir)).toEqual([]);

    writeFileSync(join(dir, "assets", "b.js.gz"), gzipSync('t="Act-CI had a problem"'));
    writeFileSync(join(dir, "assets", "c.css"), ".om-actci{}");
    const failures = checkBrand(dir);
    expect(failures).toHaveLength(2);
    expect(failures[0]).toMatch(/^assets\/b\.js\.gz: .*Act-CI had a problem/);
    expect(failures[1]).toMatch(/^assets\/c\.css: .*om-actci/);
  });
});
