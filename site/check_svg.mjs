// Inline SVG clips anything outside its `viewBox`, silently. The chain diagram shipped with
// `head + count` starting at x=246 in a 300-wide viewBox, so readers saw "head + cour" and nothing anywhere
// reported a problem -- not the build, not a test, not the browser console.
//
// This estimates each label's width from its monospace size and anchor and fails if a label leaves the box.
// The estimate is deliberately generous: a false positive costs a second look, a false negative costs a
// clipped label nobody notices.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const html = readFileSync(join(here, "index.html"), "utf8");

const svgRe = /<svg[^>]*viewBox="0 0 (\d+) (\d+)"[^>]*>([\s\S]*?)<\/svg>/g;
let svgs = 0;
let bad = 0;

for (const svg of html.matchAll(svgRe)) {
  svgs += 1;
  const vw = Number(svg[1]);
  for (const text of svg[3].matchAll(/<text([^>]*)>([^<]*)<\/text>/g)) {
    const attrs = text[1];
    const label = text[2];
    const xm = /x="([\d.]+)"/.exec(attrs);
    const x = xm ? Number(xm[1]) : 0;
    const cls = /class="([^"]*)"/.exec(attrs);
    const klass = cls ? cls[1] : "";
    let size = 11;
    if (klass.includes("d-faint")) size = 9;
    else if (klass.includes("d-mono")) size = 10;
    const anchor = /text-anchor="(\w+)"/.exec(attrs);
    const kind = anchor ? anchor[1] : "start";
    const width = label.length * size * 0.6; // monospace advance is about 0.6em
    const left = kind === "middle" ? x - width / 2 : kind === "end" ? x - width : x;
    if (left + width > vw + 1) {
      bad += 1;
      console.log(`  OVERFLOW  viewBox ${vw}  ${kind} x=${x} ends≈${(left + width).toFixed(0)}  "${label}"`);
    }
  }
}

console.log(`  ${svgs} inline SVG(s) checked, ${bad} label(s) outside their viewBox`);
if (bad) {
  console.error("\n  FAIL: an SVG label is clipped by its own viewBox. Widen the viewBox or re-anchor the text.");
  process.exit(1);
}
console.log("  OK: every inline SVG label fits inside its viewBox.");
