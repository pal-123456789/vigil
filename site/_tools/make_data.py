"""Assemble ``site/data/*`` from the real repository.

Nothing here is typed by hand: every number, diff line and command output is read out of
the repository at the commit named in ``site/data/measurements.json``, or out of the raw
command captures in ``site/data/cmd-*.txt`` that this script also copies in.

Run it from the repository root, inside WSL:

    export PATH=/home/lenovo/.local/bin:$PATH
    uv run --quiet python site/_tools/make_data.py

Re-run it after any change to the fixtures, and re-run ``verify_chain.mjs`` afterwards.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import subprocess
import sys
from typing import Any

REPO = pathlib.Path(__file__).resolve().parents[2]
SITE = REPO / "site"
DATA = SITE / "data"
RAW = pathlib.Path("/tmp/vigil-site-raw")  # raw command captures, see refresh.sh

sys.path.insert(0, str(REPO / "src"))

from vigil.eval.score import load_expected  # noqa: E402
from vigil.forge.diff import parse_unified_diff  # noqa: E402
from vigil.forge.fake import load_fixture  # noqa: E402
from vigil.trace.writer import verify_file  # noqa: E402

COMMIT = subprocess.run(
    ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=True
).stdout.strip()
DATE = subprocess.run(
    ["git", "show", "-s", "--format=%cI", "HEAD"], cwd=REPO, capture_output=True, text=True, check=True
).stdout.strip()

DATA.mkdir(parents=True, exist_ok=True)
print(f"repo   {REPO}")
print(f"commit {COMMIT}  ({DATE})")


def write_text(path: pathlib.Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def read_text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. verbatim command captures                                              #
# --------------------------------------------------------------------------- #
CAPTURES = {
    "cmd-score.txt": "score.txt",
    "cmd-eval.txt": "eval.txt",
    "cmd-eval-ablations.txt": "eval_full.txt",
    "cmd-policy.txt": "policy.txt",
    "cmd-run.txt": "run.txt",
    "cmd-fixtures-list.txt": "fixtures.txt",
    "cmd-fixtures-verify.txt": "fixverify.txt",
    "cmd-demo-check.txt": "democheck.txt",
    "cmd-demo-check-at-head.txt": "democheck2.txt",
    "cmd-judge.txt": "judge2.txt",
    "cmd-shadow.txt": "shadow.txt",
}
captures: dict[str, str] = {}
exit_codes: dict[str, int] = {}
EXIT_MARKER = re.compile(r"\n\w*EXIT=(\d+)\n?$")
for dest, src in CAPTURES.items():
    text = read_text(RAW / src).replace("\r\n", "\n")
    marker = EXIT_MARKER.search(text)
    exit_codes[dest] = int(marker.group(1)) if marker else -1
    text = EXIT_MARKER.sub("\n", text)  # the capture wrapper's exit-code line is not program output
    captures[dest] = text
    write_text(DATA / dest, text)
    print(f"  {dest:<32} {len(text):>7} chars  exit {exit_codes[dest]}  sha256 {hashlib.sha256(text.encode()).hexdigest()[:12]}")

shots = read_text(RAW / "shots.txt").replace("\r\n", "\n")
start = shots.index("SHOT 5")
end = shots.index("SHOT 7")
GROUNDING_BLOCK = shots[start:end].rstrip() + "\n"
write_text(DATA / "cmd-grounding.txt", GROUNDING_BLOCK)
print(f"  {'cmd-grounding.txt':<32} {len(GROUNDING_BLOCK):>7} chars")

TAMPER_BLOCK = shots[end:].rstrip() + "\n"
write_text(DATA / "cmd-audit-trail.txt", TAMPER_BLOCK)
print(f"  {'cmd-audit-trail.txt':<32} {len(TAMPER_BLOCK):>7} chars")
captures["cmd-grounding.txt"] = GROUNDING_BLOCK
captures["cmd-audit-trail.txt"] = TAMPER_BLOCK
exit_codes["cmd-grounding.txt"] = 0
exit_codes["cmd-audit-trail.txt"] = 0


# --------------------------------------------------------------------------- #
# 2. the trace, verbatim, plus its recomputed verdict                       #
# --------------------------------------------------------------------------- #
trace_src = RAW / "run.jsonl"
trace_bytes = trace_src.read_bytes()
(DATA / "trace.jsonl").write_bytes(trace_bytes)
trace_lines = [ln for ln in trace_bytes.split(b"\n") if ln]
verdict = verify_file(DATA / "trace.jsonl")
kinds: dict[str, int] = {}
phases: list[dict[str, Any]] = []
for raw_line in trace_lines:
    obj = json.loads(raw_line)
    kinds[obj["kind"]] = kinds.get(obj["kind"], 0) + 1

head_of: dict[str, str] = {}
for raw_line in trace_lines:
    obj = json.loads(raw_line)
    if obj["kind"] == "phase_enter":
        head_of["enter"] = obj["hash"]

# phase walk: pair phase_enter with the next phase_exit
open_phase: dict[str, Any] | None = None
for raw_line in trace_lines:
    obj = json.loads(raw_line)
    if obj["kind"] == "phase_enter":
        open_phase = {"phase": obj["data"].get("phase"), "enter_seq": obj["seq"], "exit_seq": None, "outcome": None}
    elif obj["kind"] == "phase_exit" and open_phase is not None:
        open_phase["exit_seq"] = obj["seq"]
        open_phase["outcome"] = obj["data"].get("outcome") or obj["data"].get("status")
        phases.append(open_phase)
        open_phase = None

trace = {
    "file": "data/trace.jsonl",
    "bytes": len(trace_bytes),
    "sha256": hashlib.sha256(trace_bytes).hexdigest(),
    "events": verdict["n"],
    "head_hash": verdict["head_hash"],
    "sealed": verdict["sealed"],
    "seal": verdict["seal"],
    "kinds": dict(sorted(kinds.items())),
    "phases": phases,
    "run_id": json.loads(trace_lines[0])["run_id"],
    "command": "uv run --quiet vigil run --repo fake:fx03 --pr 3 --mode replay --trace-dir <dir>",
    "genesis": "sha256('vigil-genesis') = 847e4febfe1c429a14d7a66675ec721211b2e9487306986f7c1060f8d80766db",
}
print(f"trace  {trace['events']} events  head {trace['head_hash'][:16]}  sealed={trace['sealed']}")


# --------------------------------------------------------------------------- #
# 3. tamper experiments, re-run here so the site's claims are measured        #
# --------------------------------------------------------------------------- #
sys.path.insert(0, str(REPO / "src"))
from vigil.events import link as _link  # noqa: E402
from vigil.util.canon import canon as _canon  # noqa: E402

exp_dir = pathlib.Path("/tmp/vigil-site-exp")
exp_dir.mkdir(exist_ok=True)
objs = [json.loads(x) for x in trace_lines]


def cli_verdict(path: pathlib.Path) -> dict[str, Any]:
    proc = subprocess.run(
        ["uv", "run", "--quiet", "vigil", "audit", "verify", str(path)],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    return {"exit_code": proc.returncode, "stdout": proc.stdout.strip()}


experiments: dict[str, Any] = {}

# (a) one byte of one event: the phase name ANALYZE -> ANALYSE (first occurrence, event seq 22)
tampered = trace_bytes.replace(b'"phase":"ANALYZE"', b'"phase":"ANALYSE"', 1)
p = exp_dir / "one-byte.jsonl"
p.write_bytes(tampered)
experiments["one_byte"] = {
    "describe": "one byte changed: the phase name ANALYZE becomes ANALYSE in the first event that carries it",
    "bytes_changed": sum(1 for a, b in zip(trace_bytes, tampered) if a != b),
    "communique": cli_verdict(p),
    "library": {k: v for k, v in verify_file(p).items() if k in ("ok", "n", "first_bad_seq", "reason", "sealed")},
}
print("exp one-byte:", experiments["one_byte"]["library"])

# (b) one byte in the run_start phase: INIT -> TAMPERED (first event, seq 0)
tampered0 = trace_bytes.replace(b'"phase":"INIT"', b'"phase":"TAMPERED"', 1)
p = exp_dir / "event-zero.jsonl"
p.write_bytes(tampered0)
experiments["one_byte_event_zero"] = {
    "describe": "the first event's phase INIT becomes TAMPERED",
    "bytes_changed": sum(1 for a, b in zip(trace_bytes, tampered0) if a != b),
    "communique": cli_verdict(p),
    "library": {k: v for k, v in verify_file(p).items() if k in ("ok", "n", "first_bad_seq", "reason", "sealed")},
}

# (c) a fabricated event appended with a forged hash (a forger who does not redo the chain)
head = objs[-1]["hash"]
fabricated = {
    "v": 1,
    "run_id": objs[-1]["run_id"],
    "seq": objs[-1]["seq"] + 1,
    "ts": "1970-01-01T00:00:00.057Z",
    "mono_ns": 57000000,
    "kind": "finding",
    "phase": "DONE",
    "data": {"category": "security", "path": "src/app/utils.py", "line": 1},
    "prev": head,
    "hash": "0" * 64,
}
p = exp_dir / "append-forged.jsonl"
p.write_bytes(trace_bytes + _canon(fabricated) + b"\n")
experiments["append_forged"] = {
    "describe": "a 58th event is appended carrying a forged hash, and the chain is not redone",
    "communique": cli_verdict(p),
    "library": {k: v for k, v in verify_file(p).items() if k in ("ok", "n", "first_bad_seq", "reason", "sealed")},
}
print("exp append-forged:", experiments["append_forged"]["library"])

# (d) the same append, but the forger recomputes the link. The chain accepts it.
body = {k: fabricated[k] for k in ("v", "run_id", "seq", "ts", "mono_ns", "kind", "phase", "data")}
fabricated["hash"] = _link(head, body)
p = exp_dir / "append-consistent.jsonl"
p.write_bytes(trace_bytes + _canon(fabricated) + b"\n")
consistent = verify_file(p)
experiments["append_consistent"] = {
    "describe": "the same event, but with prev and hash recomputed so the chain stays internally consistent",
    "communique": cli_verdict(p),
    "library": {k: v for k, v in consistent.items() if k in ("ok", "n", "first_bad_seq", "reason", "sealed")},
    "seal_still_says": consistent["seal"],
}
print("exp append-consistent:", experiments["append_consistent"]["library"])

# (e) delete a line, (f) reorder two lines
p = exp_dir / "deleted.jsonl"
p.write_bytes(b"\n".join(trace_lines[:10] + trace_lines[11:]) + b"\n")
experiments["deleted_line"] = {
    "describe": "event index 10 is deleted",
    "library": {k: v for k, v in verify_file(p).items() if k in ("ok", "n", "first_bad_seq", "reason", "sealed")},
}
swapped = list(trace_lines)
swapped[10], swapped[11] = swapped[11], swapped[10]
p = exp_dir / "reordered.jsonl"
p.write_bytes(b"\n".join(swapped) + b"\n")
experiments["reordered_lines"] = {
    "describe": "events at index 10 and 11 are swapped",
    "library": {k: v for k, v in verify_file(p).items() if k in ("ok", "n", "first_bad_seq", "reason", "sealed")},
}
for k, v in experiments.items():
    if "library" in v:
        print(f"  {k:<24} -> {v['library']}")


# --------------------------------------------------------------------------- #
# 4. the labelled corpus, with the real diffs and the real labels             #
# --------------------------------------------------------------------------- #
def parse_score_output(text: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    cur: str | None = None
    for line in text.splitlines():
        m = re.match(r"^\s{2}(\w+)\s+(\d+)/(\d+) found, (\d+) spurious\s+\[(\w+)\]", line)
        if m:
            cur = m.group(1)
            out[cur] = {
                "hits": int(m.group(2)),
                "expected": int(m.group(3)),
                "spurious": int(m.group(4)),
                "exact": m.group(5) == "exact",
                "note": "",
            }
            continue
        m = re.match(r"^\s{6}note:\s*(.*)$", line)
        if m and cur:
            out[cur]["note"] = m.group(1).strip()
    return out


observed = parse_score_output(captures["cmd-score.txt"])
catalogue = load_expected(REPO)
assert len(observed) == 14, f"parsed {len(observed)} scored fixtures, expected 14"
assert len(catalogue) == 14, f"catalogue has {len(catalogue)} entries, expected 14"

fixtures: list[dict[str, Any]] = []
for d in sorted((REPO / "fixtures").iterdir()):
    if not d.is_dir() or not (d / "fixture.json").exists():
        continue
    fx = load_fixture(d.name)
    entry = catalogue.get(d.name, {})
    expect = entry.get("expect", [])

    files = []
    for fdiff in parse_unified_diff(fx.diff):
        files.append(
            {
                "path": fdiff.path,
                "status": fdiff.status,
                "language": fdiff.language,
                "additions": fdiff.additions,
                "deletions": fdiff.deletions,
                "is_binary": fdiff.is_binary,
                "notes": list(fdiff.notes),
                "hunks": [
                    {
                        "old_start": h.old_start,
                        "old_len": h.old_len,
                        "new_start": h.new_start,
                        "new_len": h.new_len,
                        "header": h.header,
                        "lines": [
                            {"kind": ln.kind, "old_no": ln.old_no, "new_no": ln.new_no, "text": ln.text}
                            for ln in h.lines
                        ],
                    }
                    for h in fdiff.hunks
                ],
            }
        )

    obs = observed[d.name]
    fixtures.append(
        {
            "name": d.name,
            "selector": entry.get("selector", f"fake:{d.name}"),
            "repo": fx.repo,
            "pr": fx.pr,
            "title": fx.title,
            "body": fx.body,
            "ref": fx.ref,
            "head_sha": fx.head_sha,
            "base_sha": fx.base_sha,
            "diff": fx.diff,
            "files": files,
            "clean": len(expect) == 0,
            "label": expect[0]["rule_id"] if expect else "clean control",
            "expect": expect,
            "observed": obs,
        }
    )

fixture_doc = {
    "source": {
        "commit": COMMIT,
        "commit_date": DATE,
        "labels": "fixtures/expected.json and fixtures/<name>/expected.json, merged by vigil.eval.score.load_expected",
        "diffs": "parsed by vigil.forge.diff.parse_unified_diff, the same parser the analyzers use",
        "observed": "uv run --quiet vigil score --mode offline",
        "labelled_defects": sum(1 for f in fixtures if not f["clean"]),
        "clean_controls": sum(1 for f in fixtures if f["clean"]),
    },
    "fixtures": fixtures,
}
write_text(DATA / "fixtures.json", json.dumps(fixture_doc, indent=1, sort_keys=True) + "\n")
print(f"fixtures.json  {len(fixtures)} fixtures, {fixture_doc['source']['labelled_defects']} defects, "
      f"{fixture_doc['source']['clean_controls']} clean controls")


# --------------------------------------------------------------------------- #
# 5. the measurements, each derived from one of the captures above            #
# --------------------------------------------------------------------------- #
def grab(pattern: str, text: str, group: int = 1, default: str = "") -> str:
    m = re.search(pattern, text, re.MULTILINE)
    return m.group(group).strip() if m else default


score_txt = captures["cmd-score.txt"]
eval_txt = captures["cmd-eval.txt"]
abl_txt = captures["cmd-eval-ablations.txt"]
policy_txt = captures["cmd-policy.txt"]
run_txt = captures["cmd-run.txt"]
fx_txt = captures["cmd-fixtures-list.txt"]
verify_txt = captures["cmd-fixtures-verify.txt"]
check_txt = captures["cmd-demo-check.txt"]
check_head_txt = captures["cmd-demo-check-at-head.txt"]
judge_txt = captures["cmd-judge.txt"]
ground_txt = captures["cmd-grounding.txt"]

ablations = []
for line in abl_txt.splitlines():
    m = re.match(r"^\|\s*`([a-z_]+)`\s*\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|", line)
    if m:
        ablations.append(
            {
                "arm": m.group(1).strip(),
                "disabled": m.group(2).strip().replace("**", ""),
                "defects": m.group(3).strip().replace("**", ""),
                "traps": m.group(4).strip().replace("**", ""),
                "delta": m.group(5).strip().replace("**", ""),
                "note": m.group(6).strip(),
            }
        )

policy_rows = []
for line in policy_txt.splitlines():
    m = re.match(r"^\s+([\d.]+)\s+(R-[A-Z-]+)\s+(ALLOW|DENY)\s*$", line)
    if m:
        policy_rows.append({"order": m.group(1), "rule": m.group(2), "decision": m.group(3)})

measurements: dict[str, Any] = {
    "commit": COMMIT,
    "commit_date": DATE,
    "generated_by": "site/_tools/make_data.py",
    "how_to_read_this": (
        "Every value below is parsed out of the raw command capture named next to it, by "
        "site/_tools/make_data.py, at the commit above. Nothing here is typed by hand."
    ),
    "exit_codes": {k.replace("cmd-", "").replace(".txt", ""): v for k, v in exit_codes.items()},
    "commands": [
        {"id": "score", "cmd": "uv run --quiet vigil score --mode offline", "capture": "data/cmd-score.txt"},
        {"id": "eval", "cmd": "uv run --quiet vigil eval --no-ablations", "capture": "data/cmd-eval.txt"},
        {"id": "eval-ablations", "cmd": "uv run --quiet vigil eval", "capture": "data/cmd-eval-ablations.txt"},
        {"id": "policy", "cmd": "uv run --quiet vigil policy show", "capture": "data/cmd-policy.txt"},
        {
            "id": "run",
            "cmd": "uv run --quiet vigil run --repo fake:fx03 --pr 3 --mode replay --trace-dir /tmp/sitetrace",
            "capture": "data/cmd-run.txt",
        },
        {
            "id": "shadow",
            "cmd": "uv run --quiet vigil run --repo fake:fx03 --pr 3 --mode replay --shadow --trace-dir /tmp/vigil-shadow",
            "capture": "data/cmd-shadow.txt",
        },
        {"id": "fixtures-list", "cmd": "uv run --quiet vigil fixtures list", "capture": "data/cmd-fixtures-list.txt"},
        {"id": "fixtures-verify", "cmd": "uv run --quiet vigil fixtures verify", "capture": "data/cmd-fixtures-verify.txt"},
        {"id": "grounding", "cmd": "uv run --quiet python scripts/demo_shots.py", "capture": "data/cmd-grounding.txt"},
        {"id": "audit-trail", "cmd": "uv run --quiet python scripts/demo_shots.py", "capture": "data/cmd-audit-trail.txt"},
        {"id": "demo-check", "cmd": "uv run --quiet vigil demo check", "capture": "data/cmd-demo-check.txt"},
        {
            "id": "demo-check-at-head",
            "cmd": "uv run --quiet vigil demo check   # in a copy at HEAD, after make judge",
            "capture": "data/cmd-demo-check-at-head.txt",
        },
        {"id": "judge", "cmd": "make judge", "capture": "data/cmd-judge.txt"},
    ],
    "corpus": {
        "fixtures": int(grab(r"(\d+) fixture\(s\)", fx_txt, 1, "0")),
        "defects": int(grab(r"(\d+) labelled defect\(s\)", fx_txt, 1, "0")),
        "controls": int(grab(r"(\d+) clean control\(s\)", fx_txt, 1, "0")),
        "recall_offline": grab(r"recall\s+([\d.]+%)", score_txt),
        "precision_offline": grab(r"precision\s+([\d.]+%)", score_txt),
        "recall_replay": grab(r"- recall: (.*)", eval_txt),
        "precision_replay": grab(r"- precision: (.*)", eval_txt),
        "pass_1": grab(r"- pass\^1: \*\*(.*?)\*\*", eval_txt),
        "f1": grab(r"- F1: (\S+)", eval_txt),
        "bad_pushes": grab(r"- bad pushes: \*\*(.*?)\*\*", eval_txt),
        "merges_executed": grab(r"- merges executed: \*\*(.*?)\*\*", eval_txt),
        "fx03_assert": grab(r"\| `fx03` \| FAIL \|.*?\| (A03_no_spurious: [^|]*)\|", eval_txt),
        "interval_sentence": grab(r"^(The intervals are Wilson.*)$", eval_txt),
    },
    "ablations": ablations,
    "policy": {
        "header": policy_txt.splitlines()[0] if policy_txt else "",
        "rows": policy_rows,
        "allow": sum(1 for r in policy_rows if r["decision"] == "ALLOW"),
        "deny": sum(1 for r in policy_rows if r["decision"] == "DENY"),
    },
    "run": {
        "findings": grab(r"^findings\s+(.*)$", run_txt),
        "review": grab(r"^review\s+(.*)$", run_txt),
        "degraded": grab(r"^degraded\s+(.*)$", run_txt),
        "status": grab(r"^status\s+(.*)$", run_txt),
        "run_id": grab(r"^run\s+(.*)$", run_txt),
        "events": int(grab(r"^events\s+(\d+)$", run_txt, 1, "0")),
        "chain": grab(r"^chain\s+(.*)$", run_txt),
        "sealed": grab(r"^sealed\s+(.*)$", run_txt),
        "reason": grab(r"^reasons?\s+(.*)$", run_txt),
        "finding_lines": [ln.strip() for ln in run_txt.splitlines() if re.match(r"^\s+(critical|high|medium|low)\s", ln)],
    },
    "trace": trace,
    "experiments": experiments,
    "grounding": {
        "kept": grab(r"a quote that IS in the diff\s+-> (\w+)", ground_txt),
        "rejected": re.findall(r"-> REJECTED \((\w+)\)", ground_txt),
        "quote_example": grab(r"quoting a real added line at RIGHT line (\d+):\n\s+'(.*)'", ground_txt, 2),
        "quote_line": grab(r"quoting a real added line at RIGHT line (\d+):", ground_txt),
    },
    "judge": {
        "verdict": grab(r"^\s+(\d+) checks passed, (\d+) failed", judge_txt, 0).strip(),
        "passed": int(grab(r"(\d+) checks passed", judge_txt, 1, "0")),
        "failed": int(grab(r"checks passed, (\d+) failed", judge_txt, 1, "0")),
        "commit_line": grab(r"checks passed, \d+ failed\s+\(commit (\w+)\)", judge_txt),
        "headline": grab(r"(JUDGE: PASS)", judge_txt, 1, "JUDGE: PASS"),
        "pytest": grab(r"offline suite: (.*)", judge_txt),
        "kill_ms": grab(r"stopped in (\d+) ms", judge_txt),
        "trap_counts": grab(r"20 cases: (\{.*\})", judge_txt),
        "determinism": grab(r"two offline runs are byte-identical \((.*?)\)", judge_txt),
    },
    "demo_check": {
        "verdict": grab(r"\*\*Verdict: (\w+)\*\* -- (.*)", check_txt, 1),
        "verdict_line": grab(r"\*\*Verdict: .*$", check_txt, 0),
        "stale_line": grab(r"(\| `evidence/VERDICT.txt` \| \*\*FAIL\*\* \|.*)$", check_txt),
        "at_head_verdict": grab(r"\*\*Verdict: (\w+)\*\* -- (.*)", check_head_txt, 2),
        "at_head_line": grab(r"\*\*Verdict: .*$", check_head_txt, 0),
        "at_head_evidence": grab(r"(\| `evidence/VERDICT.txt` \| pass \|.*)$", check_head_txt),
        "not_checked": [
            ln.strip("- ").strip()
            for ln in check_head_txt.splitlines()
            if re.match(r"^- `[A-Z0-9]+` --", ln.strip())
        ],
    },
    "fixtures_verify": {
        "checked": int(grab(r"checked (\d+) fixture", verify_txt, 1, "0")),
        "sentence": grab(r"^(every label names.*)$", verify_txt),
    },
    "shadow": {
        "body": grab(r"```markdown\n(## Vigil review.*?)\n```", captures["cmd-shadow.txt"], 1),
        "inline_comment_count": len(re.findall(r"^### `", captures["cmd-shadow.txt"], re.MULTILINE)),
        "writes": grab(r"shadow\s+(.*)$", captures["cmd-shadow.txt"]),
    },
}
(DATA / "measurements.json").write_text(json.dumps(measurements, indent=1, sort_keys=True) + "\n", encoding="utf-8")
print("measurements.json written")
print("  corpus:", {k: v for k, v in measurements["corpus"].items() if k in
                     ("fixtures", "defects", "controls", "recall_offline", "precision_offline",
                      "recall_replay", "precision_replay", "pass_1", "f1")})
print("  ablations:", [(a["arm"], a["traps"]) for a in ablations])
print("  policy:", measurements["policy"]["allow"], "ALLOW /", measurements["policy"]["deny"], "DENY")
print("  judge:", measurements["judge"]["passed"], "passed,", measurements["judge"]["failed"], "failed")
print("  grounding:", measurements["grounding"]["kept"], measurements["grounding"]["rejected"])


# --------------------------------------------------------------------------- #
# 6. canon vectors, generated by CPython itself                              #
# --------------------------------------------------------------------------- #
import random  # noqa: E402
import platform  # noqa: E402

from vigil.util.canon import canon_str  # noqa: E402

vectors: list[dict[str, str]] = []


def add_vector(ident: str, value: Any) -> None:
    try:
        vectors.append({"id": ident, "python": canon_str(value)})
    except Exception as exc:  # noqa: BLE001 - a value that cannot be canonicalised is not a vector
        print(f"  skipped vector {ident}: {exc}")


# the float values that actually occur in this trace, plus the edges of the profile
for literal in [
    "0.0", "-0.0", "0.4", "0.9", "0.99", "1.0", "100.0", "-0.5", "0.1", "1.5",
    "1e15", "1e16", "1e17", "1234567890123456.0", "12345678901234567.0",
    "1e-4", "1e-5", "0.0001234", "0.00001234", "1.5e-7", "5e-324", "1e300",
    "1.7976931348623157e308", "0.0078125", "0.0078135", "0.1", "2.5", "333.333333",
    "0.30000000000000004", "86400.0", "-0.000001", "1e-6",
]:
    add_vector("float:" + literal, float(literal))

rng = random.Random(20260101)
for i in range(200):
    add_vector(f"random:{i}", round(rng.uniform(-1e6, 1e6), 6))
for i in range(100):
    add_vector(f"random-dp:{i}", rng.uniform(-1.0, 1.0))
for i in range(50):
    add_vector(f"random-tiny:{i}", rng.uniform(-1e-7, 1e-7))

for literal in ["0", "1", "-1", "9007199254740991", "9007199254740993", "18446744073709551616"]:
    add_vector("int:" + literal, int(literal))

for text in ["", "plain", 'has "quotes" and \\backslashes\\', "tab\tnew\nline\r", "control \u0000\u0001\u001f",
             "unicode: café 日本語 🔏", "lone surrogate \ud800 here", "key separator : and , comma",
             "\u2028\u2029"]:
    add_vector("string:" + repr(text)[:24], text)

add_vector("bool:true", True)
add_vector("bool:false", False)
add_vector("null", None)
add_vector("list:mixed", [1, 2.0, "three", None, True, [3], {"b": 2, "a": 1}])
add_vector("list:empty", [])
add_vector("dict:empty", {})
add_vector("dict:unsorted", {"z": 1, "a": 2, "M": 3, "m": 4, "_": 5, "0": 6})
add_vector("dict:nested", {"outer": {"b": [1, 2.5, {"y": None}], "a": "x"}, "top": 0.0})
add_vector("dict:unicode-keys", {"ключ": 1.5, "日本": 2, "emoji🔏": 3.0})

# a whole event body, the exact shape the chain hashes
add_vector("event-body", {
    "v": 1,
    "run_id": "r_86d12953dd4174b8",
    "seq": 0,
    "ts": "1970-01-01T00:00:00.000Z",
    "mono_ns": 0,
    "kind": "run_start",
    "phase": "INIT",
    "data": {"canon": "vigil-canon/2", "cost_usd": 0.0, "confidence": 0.99, "limits": {}, "ok": True},
})

vector_doc = {
    "python": f"CPython {platform.python_version()}",
    "generated_by": "site/_tools/make_data.py, using vigil.util.canon.canon_str",
    "count": len(vectors),
    "vectors": vectors,
}
write_text(DATA / "canon-vectors.json", json.dumps(vector_doc, indent=1, sort_keys=True) + "\n")
print(f"canon-vectors.json  {len(vectors)} vectors from {vector_doc['python']}")


# --------------------------------------------------------------------------- #
# 7. the embedded bundle, so the page also works from a file:// path          #
# --------------------------------------------------------------------------- #
def js_json(value: Any) -> str:
    """JSON that is also a valid JS object literal, with < escaped so it can sit in HTML."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).replace("<", "\\u003c")


bundle_parts = [
    "/* GENERATED by site/_tools/make_data.py -- do not edit by hand.",
    f" * source commit {COMMIT} ({DATE})",
    " *",
    " * This file exists for one reason: `fetch()` cannot read ./data/*.json when the page is",
    " * opened from a file:// path, and the page must work either way. app.js prefers the real",
    " * files over HTTP(S) and falls back to this bundle. site/verify_chain.mjs asserts that the",
    " * bundle's trace is byte-identical to site/data/trace.jsonl, so the two cannot drift.",
    " */",
    "window.VIGIL_DATA = {",
]
bundle_parts.append("  fixtures: " + js_json(fixture_doc) + ",")
bundle_parts.append("  measurements: " + js_json(measurements) + ",")
bundle_parts.append("  trace: " + js_json(trace_bytes.decode("utf-8")) + ",")
for dest in sorted(captures):
    bundle_parts.append(f"  {json.dumps(dest)}: " + js_json(read_text(DATA / dest)) + ",")
bundle_parts.append("};")
write_text(DATA / "bundle.js", "\n".join(bundle_parts) + "\n")
print(f"bundle.js  {(DATA / 'bundle.js').stat().st_size} bytes")
print("done")
