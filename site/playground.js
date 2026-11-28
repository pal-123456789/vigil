// Live analyzer playground.
//
// Runs the rule engine (./analyzers.js — a JavaScript PORT of the Python analyzers) against a fixture from
// the committed corpus, or against a diff the visitor pastes. The Python agent is the source of truth; this
// view exists so a visitor can drive the rules instead of reading about them, and it states plainly when the
// port's output matches the Python output for the selected fixture.
//
// `site/check_analyzers.mjs` asserts the port reproduces Python on all fourteen fixtures, and CI runs it, so
// the parity badge on screen is backed by a build check rather than by this file's optimism.

import { analyze } from "./analyzers.js";

const data = window.VIGIL_ANALYZER_DATA;

const select = document.querySelector("#play-fixture");
const input = document.querySelector("#play-diff");
const runBtn = document.querySelector("#play-run");
const clearBtn = document.querySelector("#play-clear");
const statusEl = document.querySelector("#play-status");
const countEl = document.querySelector("#play-count");
const findingsEl = document.querySelector("#play-findings");
const expectEl = document.querySelector("#play-expectation");

function el(tag, attrs = {}, text = "") {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") node.className = value;
    else node.setAttribute(key, value);
  }
  if (text) node.textContent = text;
  return node;
}

/** The added lines of a unified diff, with their NEW-side line numbers. */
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

function setStatus(text) {
  if (statusEl) statusEl.textContent = text;
}

function fillSelect() {
  if (!data || !select) return;
  const fixtures = Object.values(data.fixtures).sort((a, b) => a.name.localeCompare(b.name));
  for (const fixture of fixtures) {
    select.append(el("option", { value: fixture.name }, `${fixture.name} · ${fixture.kind}`));
  }
  select.value = fixtures.some((f) => f.name === "fx03") ? "fx03" : fixtures[0].name;
  loadSelected();
}

function loadSelected() {
  const fixture = data && data.fixtures[select.value];
  if (!fixture) return;
  input.value = fixture.diff;
  setStatus(`${fixture.name}: ${fixture.note}`);

  expectEl.replaceChildren();
  if (fixture.kind === "control") {
    expectEl.append(
      el("div", { class: "play-expect-clean" }, "Clean control — the correct answer is no findings at all."),
    );
  } else {
    for (const item of fixture.expect) {
      expectEl.append(
        el(
          "div",
          { class: "play-expect-item" },
          `labeled: ${item.rule_id} at ${item.path}:${item.line} · ${item.severity} — ${item.why}`,
        ),
      );
    }
  }
  findingsEl.replaceChildren(el("p", { class: "muted" }, "Press Run rules to analyse the added lines."));
  countEl.textContent = "not run";
}

function renderFindings(findings, addedCount) {
  findingsEl.replaceChildren();
  countEl.textContent = `${findings.length} finding${findings.length === 1 ? "" : "s"} · ${addedCount} added line${addedCount === 1 ? "" : "s"}`;

  if (!findings.length) {
    findingsEl.append(
      el(
        "div",
        { class: "play-result-empty" },
        "No findings. For a clean control that is the correct result; for a labeled fixture, compare against the Python line below.",
      ),
    );
    return;
  }

  for (const finding of findings) {
    const card = el("article", { class: `play-result play-sev-${finding.severity}` });
    const top = el("div", { class: "play-result-top" });
    top.append(el("code", { class: "play-rule" }, finding.rule_id));
    top.append(el("span", { class: "play-severity" }, finding.severity));
    card.append(top);
    card.append(el("strong", { class: "play-title" }, finding.title));
    card.append(el("code", { class: "play-anchor" }, `${finding.path}:${finding.line}`));
    card.append(el("p", { class: "play-why" }, finding.why || "The rule matched this added line."));
    findingsEl.append(card);
  }
}

function run() {
  const added = parseAddedLines(input.value);
  const findings = analyze(added);
  renderFindings(findings, added.length);

  const fixture = data && data.fixtures[select.value];
  if (!fixture) {
    setStatus("Ran the browser rule port. Pasted diffs stay in this browser; nothing was uploaded.");
    return;
  }

  const py = fixture.python_findings.map((f) => `${f.rule_id}@${f.path}:${f.line}`).sort();
  const js = findings.map((f) => `${f.rule_id}@${f.path}:${f.line}`).sort();
  const same = py.length === js.length && py.every((value, index) => value === js[index]);

  const badge = el(
    "div",
    { class: `play-parity ${same ? "is-match" : "is-drift"}` },
    same
      ? `matches the Python agent · ${py.length} finding${py.length === 1 ? "" : "s"}`
      : `the port differs from Python · browser ${js.length}, Python ${py.length}`,
  );
  const pythonLine = el("div", { class: "play-python" });
  pythonLine.append(el("span", { class: "play-python-label" }, "python (source of truth)"));
  pythonLine.append(el("code", {}, py.join("  ·  ") || "(none)"));

  findingsEl.append(badge, pythonLine);
  setStatus(
    same
      ? "The browser rules agree with the Python analyzers on this fixture."
      : "The port disagrees with Python here — the Python agent is the source of truth.",
  );
}

select?.addEventListener("change", loadSelected);
runBtn?.addEventListener("click", run);
clearBtn?.addEventListener("click", () => {
  input.value = "";
  findingsEl.replaceChildren(el("p", { class: "muted" }, "Paste a unified diff, or choose a fixture above."));
  expectEl.replaceChildren();
  countEl.textContent = "not run";
  setStatus("Cleared.");
});

fillSelect();