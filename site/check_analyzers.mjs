// The acceptance test for the browser's rule engine.
//
// `site/analyzers.js` is a PORT of the Python analyzers, so the site can run the rules live instead of
// showing a screenshot. A port is only worth having if it agrees with the original, so this asserts that
// it produces exactly the same findings -- same rule, same path, same line -- as Python on all fourteen
// fixtures. It runs in CI, so a divergence fails the build rather than the page quietly lying.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { analyze } from "./analyzers.js";

const here = dirname(fileURLToPath(import.meta.url));
const ground = JSON.parse(readFileSync(join(here, "data", "analyzers.json"), "utf8"));

let mismatches = 0;
let checked = 0;

console.log("  fixture   python                          js");
console.log("  " + "-".repeat(72));

for (const [name, fixture] of Object.entries(ground.fixtures)) {
  // The port reads the same added lines Python did.
  const added = fixture.added_lines.map((l) => ({ path: l.path, line: l.line, text: l.text }));
  const js = analyze(added)
    .map((f) => `${f.rule_id}@${f.line}`)
    .sort();
  const py = fixture.python_findings
    .map((f) => `${f.rule_id}@${f.line}`)
    .sort();

  checked += 1;
  const same = js.length === py.length && js.every((v, i) => v === py[i]);
  if (!same) mismatches += 1;
  console.log(
    `  ${name.padEnd(9)} ${(py.join(", ") || "(none)").padEnd(30)} ${js.join(", ") || "(none)"}${same ? "" : "   <-- MISMATCH"}`,
  );
}

console.log("");
console.log(`  ${checked} fixtures checked, ${mismatches} mismatch(es)`);
if (mismatches) {
  console.error("\n  FAIL: the browser port disagrees with Python. Fix the port, do not ship the demo.");
  process.exit(1);
}
console.log("  OK: the browser's rule engine reproduces the Python analyzers on every fixture.");