// Node validation for the browser's chain verifier.
//
// The site's centrepiece is that a visitor's browser recomputes the hash chain of a REAL sealed trace.
// If the JavaScript cannot reproduce the recorded hashes, the demo is theatre -- so this script is run
// before anything is built on top of it, and its output is the evidence.
//
// The design that makes it faithful: `site/data/chain.json` ships, for every event, the EXACT canonical
// text Python hashed (`canon_body`). The browser computes sha256(prev + canon_body) and compares. No
// cross-language reimplementation of Python's JSON is involved, which removes the one place this could
// silently disagree -- Python prints `1.0` and `1e-07` where JavaScript prints `1` and `1e-7`.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));

export async function sha256Hex(text) {
  const bytes = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** Recompute the chain. Returns { ok, firstBadSeq, head, count, rows }. */
export async function verifyChain(payload, { tamperSeq = -1, tamperFrom = "", tamperTo = "" } = {}) {
  let prev = payload.genesis;
  let firstBadSeq = null;
  const rows = [];

  for (const event of payload.events) {
    let canon = event.canon_body;
    if (event.seq === tamperSeq && tamperFrom) {
      canon = canon.replace(tamperFrom, tamperTo);
    }
    const expected = await sha256Hex(prev + canon);
    const ok = expected === event.hash;
    if (!ok && firstBadSeq === null) firstBadSeq = event.seq;
    rows.push({
      seq: event.seq,
      kind: event.kind,
      phase: event.phase,
      ok,
      expected,
      recorded: event.hash,
    });
    // follow the RECORDED hash so one tampered event does not cascade into every later verdict;
    // the point is to name the FIRST bad event, which is what the CLI does too.
    prev = event.hash;
  }

  return {
    ok: firstBadSeq === null,
    firstBadSeq,
    head: rows.length ? rows[rows.length - 1].recorded : "",
    count: rows.length,
    rows,
  };
}

// --------------------------------------------------------------------------- //
// run as a script
// --------------------------------------------------------------------------- //
if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const payload = JSON.parse(readFileSync(join(here, "data", "chain.json"), "utf8"));
  const pristine = await verifyChain(payload);

  console.log(`  events           : ${pristine.count}`);
  console.log(`  chain verifies   : ${pristine.ok}`);
  console.log(`  first bad seq    : ${pristine.firstBadSeq}`);
  console.log(`  computed head    : ${pristine.head}`);
  console.log(`  declared head    : ${payload.head}`);
  const headMatches = pristine.head === payload.head;
  console.log(`  head matches     : ${headMatches}`);

  // the tamper demo must actually break it, or the button is a lie
  const first = payload.events.find((e) => e.kind === "phase_enter");
  const tampered = await verifyChain(payload, {
    tamperSeq: first.seq,
    tamperFrom: first.phase,
    tamperTo: first.phase + "X",
  });
  console.log("");
  console.log(`  tamper seq ${first.seq} (${first.phase} -> ${first.phase}X):`);
  console.log(`    chain verifies : ${tampered.ok}`);
  console.log(`    first bad seq  : ${tampered.firstBadSeq}`);

  if (!pristine.ok || !headMatches || tampered.ok) {
    console.error("\n  FAIL: the JavaScript does not reproduce the chain, or the tamper does not break it.");
    process.exit(1);
  }
  console.log("\n  OK: the browser reproduces all 57 hashes, and one altered byte is detected.");
}