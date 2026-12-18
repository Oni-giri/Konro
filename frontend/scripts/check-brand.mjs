// Fails when the built app says Act-CI anywhere: the product is Konro (ACT-54). Scans every file
// in dist (JS strings, HTML, CSS, the manifest; .gz copies unpacked), not just what one page shows.
// tests/test_konro_brand.py checks the server's side (its pages, errors and the admin API schema).
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { gunzipSync } from "node:zlib";

/**
 * What may sit between "Act" and "CI": nothing, spaces of any kind, hyphens and dashes of any
 * kind, invisible joiners, dots, middle dots, and the quotes, commas and plus signs left between
 * the parts when the bundle splits a string ("Act"+"-CI", children:[`Act`,`-`,`CI`]).
 */
const SEPARATOR = String.raw`[\s\-_.,+'"` + "`" + String.raw`\u00ad\u00b7\u200b-\u200d\u2010-\u2015\u2022\u2060\u2212\ufeff]{0,10}`;

/**
 * The old name in any spelling: Act-CI, Act CI, Act‑CI, act_ci, actci, ActCi, ACT_CI, Act-CIs.
 * Not inside a longer word ("react circle", "exact"): no letter before it, unless it starts a
 * camel-case part (konroActCiReload), and no lowercase letter after it but a plural s (an
 * uppercase one can follow: __actCiEarlyReads). Case is spelled out because the i flag would make
 * those lookarounds refuse uppercase letters too. tests/test_konro_brand.py has the same rule.
 */
export const OLD_NAME = new RegExp(
  String.raw`(?:(?<![A-Za-z])[Aa]|(?<=[a-z])A)[Cc][Tt]${SEPARATOR}[Cc][Ii](?!s[a-z]|[a-rt-z])`,
  "g",
);

/**
 * Text with its escapes written out, so "Act\u00a0CI" in a JS string or "Act&#8209;CI" in HTML
 * reads as the characters a person sees. In CSS, also "\2011 ", and a `content` value's strings
 * joined as the browser shows them (`content: "Ac" "t-CI"` reads "Act-CI").
 * @param {string} text
 * @param {boolean} [css]
 */
export function decodeEscapes(text, css = false) {
  /** @param {string} hex */
  const char = (hex) => {
    const code = parseInt(hex, 16);
    return code <= 0x10ffff ? String.fromCodePoint(code) : "\ufffd";
  };
  let out = text
    .replace(/\\u\{([0-9a-fA-F]{1,6})\}/g, (_, hex) => char(hex))
    .replace(/\\u([0-9a-fA-F]{4})/g, (_, hex) => char(hex))
    .replace(/\\x([0-9a-fA-F]{2})/g, (_, hex) => char(hex))
    .replace(/&#x([0-9a-fA-F]{1,6});/gi, (_, hex) => char(hex))
    .replace(/&#([0-9]{1,7});/g, (_, dec) => char(Number(dec).toString(16)))
    .replace(/&(nbsp|shy|hyphen|dash|ndash|mdash|minus|middot);/g, (_, name) => NAMED[name] ?? "");
  if (css) {
    out = out
      .replace(/\\([0-9a-fA-F]{1,6}) ?/g, (_, hex) => char(hex))
      .replace(/content\s*:[^;}]*/gi, (value) => value.replace(/["']\s*["']/g, ""));
  }
  return out;
}

/** @type {Record<string, string>} */
const NAMED = { nbsp: "\u00a0", shy: "\u00ad", hyphen: "\u2010", dash: "\u2010", ndash: "\u2013", mdash: "\u2014", minus: "\u2212", middot: "\u00b7" };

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
  // The Compose project name every installation uses, new ones too (`docker compose -p act-ci`):
  // the Backup page's commands name it, so they work from any folder, for every install.
  "docker compose -p act-ci exec",
];

/**
 * Where the old name appears in text (escapes written out) outside the allowed strings.
 * @param {string} raw
 * @param {{ css?: boolean }} [options]
 * @returns {string[]} each hit with a little text around it
 */
export function oldNames(raw, { css = false } = {}) {
  const text = decodeEscapes(raw, css);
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
      for (const hit of oldNames(text, { css: /\.css(\.gz)?$/.test(entry.name) })) failures.push(`${relative(dist, path)}: …${hit}…`);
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
