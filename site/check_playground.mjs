// The acceptance test for the LIVE PLAYGROUND, which is a different claim from the rule port's.
//
// `check_analyzers.mjs` proves the rule engine agrees with Python given a list of added lines. The
// playground does not receive a list -- it receives a unified diff and has to parse it. So this asserts the
// WHOLE path a visitor takes: paste a diff, parse it, run the rules, get the same findings Python did.
//
// A parser bug would pass `check_analyzers.mjs` and fail here, which is exactly why both exist.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { analyze } from "./analyzers.js";

const here = dirname(fileURLToPath(import.meta.url));
const data = JSON.parse(readFileSync(join(here, "data", "analyzers.json"), "utf8"));

/** The added lines of a unified diff with their NEW-side line numbers. Must match playground.js. */
export function parseAddedLines(diff) {
  const out = [];
  let path = "";
  let newLine = 0;
  for (const line of String(diff).replace(/\r\n/g, "\n").split("\n")) {
    if (line.startsWith("+++ b/")) {
      path = line.slice(6);
    } else if (line.startsWith("@@")) {
      const match = /\+(\d+)/.exec(line);
      if (match) newLine = Number(match[1]);
    } else if (line.startsWith("+") && !line.startsWith("+++")) {
      out.push({ path, line: newLine, text: line.slice(1) });
      newLine += 1;
    } else if (line.startsWith(" ")) {
      newLine += 1;
    }
  }
  return out;
}

let checked = 0;
let mismatches = 0;

console.log("  fixture   added   python vs playground (from the raw diff)");
console.log("  " + "-".repeat(68));

for (const [name, fixture] of Object.entries(data.fixtures)) {
  const added = parseAddedLines(fixture.diff);
  const js = analyze(added)
    .map((f) => `${f.rule_id}@${f.path}:${f.line}`)
    .sort();
  const py = fixture.python_findings
    .map((f) => `${f.rule_id}@${f.path}:${f.line}`)
    .sort();

  checked += 1;
  const same = js.length === py.length && js.every((v, i) => v === py[i]);
  if (!same) mismatches += 1;
  console.log(
    `  ${name.padEnd(9)} ${String(added.length).padStart(4)}    ${(py.join(", ") || "(none)").padEnd(28)} ${same ? "match" : "MISMATCH: " + (js.join(", ") || "(none)")}`,
  );
}

console.log("");
console.log(`  ${checked} fixtures analysed from their RAW diffs, ${mismatches} mismatch(es)`);

// A parser that silently found no lines would "pass" every clean control, so assert the corpus actually
// produces lines to analyse. Otherwise this check could not fail.
const totalAdded = Object.values(data.fixtures).reduce((sum, f) => sum + parseAddedLines(f.diff).length, 0);
console.log(`  ${totalAdded} added lines parsed across the corpus`);
if (totalAdded < 20) {
  console.error("\n  FAIL: the diff parser found almost nothing; it is not exercising the corpus.");
  process.exit(1);
}
if (mismatches) {
  console.error("\n  FAIL: the playground disagrees with Python. Fix the parser or the port.");
  process.exit(1);
}
console.log("  OK: a visitor's whole path — diff in, findings out — matches the Python agent.");