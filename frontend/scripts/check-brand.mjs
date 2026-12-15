// Fails when the built app says Act-CI anywhere: the product is Konro (ACT-54). Scans every file
// in dist (JS strings, HTML, CSS, the manifest; .gz copies unpacked), not just what one page shows.
// tests/test_konro_brand.py checks the server's side (its pages, errors and the admin API schema).
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { gunzipSync } from "node:zlib";

/**
 * The old name in any spelling: Act-CI, Act CI, act_ci, actci, ActCi, ACT_CI. Not inside a longer
 * word ("react circle", "exact"), so a letter can't come before it or a lowercase letter after it
 * (an uppercase one can: __actCiEarlyReads). Case is spelled out because the i flag would make
 * that lookahead refuse uppercase letters too.
 */
export const OLD_NAME = /(?<![A-Za-z])[Aa][Cc][Tt][-_ ]?[Cc][Ii](?![a-z])/g;

/**
 * Text that may keep the old name, because it names something that still exists under it for
 * existing installations, as main's Konro rebrand decided (ACT-54). Exact strings only.
 */
export const ALLOWED = [
  // The folder a repository's own runner image is built from (runner_build.CONTEXT_DIR), which
  // repositories already have: the Repos page names it in the "build the runner image" option.
  ".act-ci",
  // The Python package's folder, named in index.html's comment about the shared stylesheet.
  "src/act_ci/",
];

/**
 * Where the old name appears in text outside the allowed strings.
 * @param {string} text
 * @returns {string[]} each hit with a little text around it
 */
export function oldNames(text) {
  /** @type {Array<[number, number]>} */
  const allowed = [];
  for (const literal of ALLOWED) {
    for (let at = text.indexOf(literal); at !== -1; at = text.indexOf(literal, at + 1)) {
      allowed.push([at, at + literal.length]);
    }
  }
  /** @type {string[]} */
  const hits = [];
  for (const match of text.matchAll(OLD_NAME)) {
    const start = match.index;
    const end = start + match[0].length;
    if (allowed.some(([from, to]) => from <= start && end <= to)) continue;
    hits.push(text.slice(Math.max(0, start - 30), end + 30).replace(/\s+/g, " "));
  }
  return hits;
}

/**
 * Every hit in a build folder, as "file: text around it".
 * @param {string} dist
 * @returns {string[]}
 */
export function checkBrand(dist) {
  /** @type {string[]} */
  const failures = [];
  /** @param {string} dir */
  const walk = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const path = join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(path);
        continue;
      }
      const raw = readFileSync(path);
      const text = (entry.name.endsWith(".gz") ? gunzipSync(raw) : raw).toString("utf8");
      for (const hit of oldNames(text)) failures.push(`${relative(dist, path)}: …${hit}…`);
    }
  };
  walk(dist);
  return failures;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const failures = checkBrand(fileURLToPath(new URL("../dist/", import.meta.url)));
  if (failures.length) {
    console.error(`The build still says Act-CI (the product is Konro):\n  ${failures.join("\n  ")}`);
    process.exit(1);
  }
  console.log("Name check passed: the build says Konro only.");
}
