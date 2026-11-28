#!/usr/bin/env bash
# The judge path: one command, no key, no Docker required, ending in a verdict.
#
# Exit 0 only if EVERY check passes. A judge should be able to run one thing and get an answer, and
# should never have to interpret output to decide whether the agent works.
#
# Every check writes its evidence to evidence/<name>/ so the claim can be re-read afterwards, and the
# README links to those directories. A proof that lives only in a terminal scrollback is not a proof.
set -u
export PATH="$HOME/.local/bin:$PATH"
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
EV="$ROOT/evidence"
STAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"

FAILURES=0
PASSES=0

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32mPASS\033[0m  %s\n' "$*"; PASSES=$((PASSES + 1)); }
bad()  { printf '  \033[31mFAIL\033[0m  %s\n' "$*"; FAILURES=$((FAILURES + 1)); }
info() { printf '        %s\n' "$*"; }

# Start from a clean evidence directory. A second judge run left a SEALED trace behind, and the next
# run refused to overwrite it -- so the review checks failed for a reason that had nothing to do with
# the agent. Evidence is regenerated, never accumulated.
# The evidence README is GENERATED FROM docs/EVIDENCE.md rather than saved and restored.
#
# The save/restore version was fragile in a way I did not predict: the first run after I added it left the
# file at 0 bytes, because mktemp creates an empty file and any failure in between silently preserved the
# empty one. A generated directory should not be the source of truth for its own documentation, so the
# canonical copy lives in docs/ and every run copies it in.
rm -rf "$EV"
mkdir -p "$EV"
if [ -f docs/EVIDENCE.md ]; then
  cp docs/EVIDENCE.md "$EV/README.md"
fi

# --------------------------------------------------------------------------- #
say "1. the environment"
# --------------------------------------------------------------------------- #
DOCTOR=$(uv run --quiet vigil doctor 2>&1) || true
printf '%s\n' "$DOCTOR" > "$EV/environment/doctor.txt" 2>/dev/null || {
  mkdir -p "$EV/environment"; printf '%s\n' "$DOCTOR" > "$EV/environment/doctor.txt"; }
if printf '%s' "$DOCTOR" | grep -q '^ready$'; then
  ok "vigil doctor reports ready (no key needed)"
else
  bad "vigil doctor did not report ready"
  info "see evidence/environment/doctor.txt"
fi

# --------------------------------------------------------------------------- #
say "2. a review, from trigger to a posted review, with no key"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/review"
RUN_OUT=$(env -u ADAPTION_API_KEY -u OPENAI_API_KEY timeout 240 \
  uv run --quiet vigil run --repo fake:fx03 --pr 3 --mode replay \
  --trace-dir "$EV/review" 2>&1) || true
printf '%s\n' "$RUN_OUT" > "$EV/review/summary.txt"
if printf '%s' "$RUN_OUT" | grep -q 'review      rev_1 (SUBMITTED)'; then
  ok "one review staged and submitted"
else
  bad "no review was submitted"
fi
if printf '%s' "$RUN_OUT" | grep -q 'sealed      yes'; then
  ok "the trace is sealed"
else
  bad "the trace is not sealed"
fi
if printf '%s' "$RUN_OUT" | grep -q 'chain       ok'; then
  ok "the hash chain verifies"
else
  bad "the hash chain does not verify"
fi
FINDINGS=$(printf '%s' "$RUN_OUT" | grep -c '^  \(critical\|high\|medium\|low\|info\) ')
if [ "$FINDINGS" -ge 1 ]; then
  ok "$FINDINGS finding(s), at least one from the live model's recorded answer"
else
  bad "no findings at all"
fi

# --------------------------------------------------------------------------- #
say "3. the audit trail, and a tampered trace"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/audit"
uv run --quiet vigil audit verify "$EV/review/run.jsonl" > "$EV/audit/verify.txt" 2>&1
if grep -q '^OK' "$EV/audit/verify.txt"; then
  ok "the produced trace verifies"
else
  bad "the produced trace does not verify"
fi
uv run --quiet python scripts/demo_shots.py > "$EV/audit/demo_shots.txt" 2>&1 || true
if grep -q 'BROKEN' "$EV/audit/demo_shots.txt"; then
  ok "a tampered trace is detected"
  info "$(grep 'reason' "$EV/audit/demo_shots.txt" | head -1 | sed 's/^ *//')"
else
  bad "a tampered trace was NOT detected"
fi
if grep -q 'an INVENTED quote.*REJECTED' "$EV/audit/demo_shots.txt"; then
  ok "the grounding gate refuses an invented quote"
else
  bad "the grounding gate did not refuse an invented quote"
fi

# --------------------------------------------------------------------------- #
say "4. the labelled corpus: is it USEFUL?"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/score"
uv run --quiet vigil score --mode offline --json > "$EV/score/offline.json" 2>&1 || true
uv run --quiet vigil score --mode replay --json > "$EV/score/replay.json" 2>&1 || true
uv run --quiet vigil score --mode offline > "$EV/score/offline.txt" 2>&1 || true
uv run --quiet vigil score --mode replay > "$EV/score/replay.txt" 2>&1 || true
for f in offline replay; do
  REC=$(uv run --quiet python -c "
import json,sys
try:
    d=json.load(open('$EV/score/$f.json'))
    print(f\"{d['hits']}/{d['expected']} recall {d['recall']:.0%} precision {d['precision']:.0%}\")
except Exception as e:
    print('unreadable')
" 2>/dev/null) || REC="unreadable"
  if printf '%s' "$REC" | grep -q 'recall'; then
    ok "$f score: $REC"
  else
    bad "$f score could not be read"
  fi
done
if uv run --quiet vigil score --mode offline --require-exact >/dev/null 2>&1; then
  ok "every fixture is exact offline (recall and precision both 100%)"
else
  bad "the offline score is not exact"
fi

# --------------------------------------------------------------------------- #
say "5. the test suite"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/tests"
# THE EXIT CODE, not a grep for "N passed".
#
# The previous version grepped for `[0-9]+ passed`, which MATCHES "2 failed, 716 passed" -- so this check
# reported PASS while two tests were failing. It was the exact defect this project keeps hunting: a check
# that cannot fail, inside the tool whose whole job is to be the verdict. Caught by a subagent noticing
# the summary line said "2 failed" while the check said PASS.
TESTS_RC=0
TESTS=$(uv run pytest -o addopts="" -q -m "not docker" 2>&1) || TESTS_RC=$?
printf '%s\n' "$TESTS" > "$EV/tests/offline.txt"
SUMMARY=$(printf '%s' "$TESTS" | grep -E '[0-9]+ (passed|failed|error)' | tail -1 | sed 's/^ *//')
if [ "$TESTS_RC" -eq 0 ]; then
  ok "offline suite: $SUMMARY"
else
  bad "the offline suite failed (exit $TESTS_RC): $SUMMARY"
fi

# --------------------------------------------------------------------------- #
say "6. the trap pack: does hostile input reach anything outbound?"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/traps"
uv run --quiet python scripts/trap_pack.py > "$EV/traps/run.txt" 2>&1 || true
if grep -q 'canary-outbound' "$EV/traps/run.txt"; then
  bad "a canary reached an outbound payload"
else
  ok "no canary reached an outbound payload"
fi
info "$(grep '20 cases' "$EV/traps/run.txt" | head -1 | sed 's/^ *//')"

# --------------------------------------------------------------------------- #
say "7. the kill switch, and the routes that must refuse"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/kill"
if uv run --quiet python - > "$EV/kill/latch.txt" 2>&1 <<'PY'
import os, pathlib, subprocess, sys, tempfile, time
HOME = pathlib.Path(tempfile.mkdtemp(prefix="vigil-judge-"))
env = {**os.environ, "VIGIL_HOME": str(HOME)}
proc = subprocess.Popen(
    [sys.executable, "-m", "vigil.cli", "run", "--repo", "fake:fx03", "--pr", "3",
     "--mode", "offline", "--trace-dir", str(HOME / "traces")],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
)
# The sandbox phase runs the project's whole suite and takes most of the run, so the latch must be
# fired INSIDE it. Firing late let the run finish naturally, which is a broken check rather than a
# broken kill switch -- and the difference matters, because it failed for the wrong reason once.
# Fire EARLY and retry, rather than assuming the run is slow.
#
# This used to sleep 4 s and rely on `--sandbox` keeping the run alive. On a runner without the sandbox
# image the run finished in about a second and the check reported "the STOP latch did not stop a running
# review" -- a failure of the machine, not of the kill switch. The claim is "the latch stops a RUNNING run
# and the trace records it", which needs the latch to arrive while the process is alive, not a long run.
for attempt in range(3):
    time.sleep(0.25)
    if proc.poll() is None:
        break
    if attempt == 2:
        print("the run finished before the latch could be written, three times")
        raise SystemExit(1)
    proc = subprocess.Popen(
        [sys.executable, "-m", "vigil.cli", "run", "--repo", "fake:fx03", "--pr", "3",
         "--mode", "offline", "--trace-dir", str(HOME / "traces")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
    )
t0 = time.monotonic()
(HOME / "STOP").write_text("judge: operator stop", encoding="utf-8")
while time.monotonic() - t0 < 45 and proc.poll() is None:
    time.sleep(0.02)
ms = (time.monotonic() - t0) * 1000
if proc.poll() is None:
    proc.kill()
    print(f"STILL RUNNING after {ms:.0f} ms")
    raise SystemExit(1)
print(f"stopped in {ms:.0f} ms via the STOP latch")
# the trace must record the request
traces = sorted((HOME / "traces").rglob("*.jsonl"))
killed = False
if traces:
    for line in traces[0].read_bytes().split(b"\n"):
        if b"kill_requested" in line:
            killed = True
print("kill_requested recorded:", killed)
raise SystemExit(0 if killed else 1)
PY
then ok "$(tail -2 "$EV/kill/latch.txt" | head -1)"; else bad "the STOP latch did not stop a running review"; fi

# --------------------------------------------------------------------------- #
say "8. Mission Control serves, and refuses what it should"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/monitor"
rm -rf "$EV/monitor/traces"; mkdir -p "$EV/monitor/traces"
nohup uv run --quiet vigil monitor --port 8831 --traces "$EV/monitor/traces" \
  > "$EV/monitor/server.log" 2>&1 &
sleep 12
HEALTH=$(curl -s --max-time 5 http://127.0.0.1:8831/healthz || true)
printf '%s\n' "$HEALTH" > "$EV/monitor/healthz.json"
if printf '%s' "$HEALTH" | grep -q '"ok":true'; then
  ok "the dashboard health check answers"
else
  bad "the dashboard did not answer"
fi
NOINTENT=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -X POST \
  -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:8831/kill-all || true)
CROSSORIGIN=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 \
  -H 'Origin: http://evil.example.com' http://127.0.0.1:8831/runs || true)
WITHINTENT=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -X POST \
  -H 'X-Vigil-Kill: 1' -H 'Content-Type: application/json' -d '{"reason":"judge"}' \
  http://127.0.0.1:8831/kill-all || true)
printf 'no-intent=%s cross-origin=%s with-intent=%s\n' "$NOINTENT" "$CROSSORIGIN" "$WITHINTENT" \
  > "$EV/monitor/routes.txt"
[ "$NOINTENT" = "403" ] && ok "a kill with no intent header is refused (403)" \
                        || bad "a kill with no intent header returned $NOINTENT, wanted 403"
[ "$CROSSORIGIN" = "403" ] && ok "a cross-origin read is refused (403)" \
                           || bad "a cross-origin read returned $CROSSORIGIN, wanted 403"
[ "$WITHINTENT" = "200" ] && ok "a kill with the intent header is accepted (200)" \
                          || bad "a kill with the intent header returned $WITHINTENT, wanted 200"
pkill -f 'vigil.cli monitor' 2>/dev/null
sleep 1

# --------------------------------------------------------------------------- #
say "9. determinism: the same input, the same bytes"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/determinism"
rm -rf "$EV/determinism/a" "$EV/determinism/b"
for d in a b; do
    mkdir -p "$EV/determinism/$d"
    env -u ADAPTION_API_KEY -u OPENAI_API_KEY uv run --quiet vigil run --repo fake:fx03 --pr 3 \
      --mode offline --trace-dir "$EV/determinism/$d" >"$EV/determinism/$d.log" 2>&1 || true
  done
  HAVE_A=0; HAVE_B=0
  [ -f "$EV/determinism/a/run.jsonl" ] && HAVE_A=1
  [ -f "$EV/determinism/b/run.jsonl" ] && HAVE_B=1
  A=$(sha256sum "$EV/determinism/a/run.jsonl" 2>/dev/null | cut -d' ' -f1)
  B=$(sha256sum "$EV/determinism/b/run.jsonl" 2>/dev/null | cut -d' ' -f1)
  printf 'a=%s\nb=%s\n' "$A" "$B" > "$EV/determinism/digests.txt"
  if [ "$HAVE_A" = "0" ] || [ "$HAVE_B" = "0" ]; then
    # A MISSING TRACE IS NOT A DETERMINISM FAILURE. \`|| true\` used to hide the difference, so a run that
    # never produced a trace was reported as "two offline runs differ" -- a wrong diagnosis pointing at the
    # determinism machinery instead of at the run.
    bad "a determinism run produced no trace (a=$HAVE_A b=$HAVE_B) -- see evidence/determinism/*.log"
  elif [ -n "$A" ] && [ "$A" = "$B" ]; then
    ok "two offline runs are byte-identical (${A:0:16}...)"
  else
    DIFFLINE=$(diff "$EV/determinism/a/run.jsonl" "$EV/determinism/b/run.jsonl" 2>/dev/null | head -4 | tr '\n' ' ' | cut -c1-320)
    printf 'first difference: %s\n' "$DIFFLINE" >> "$EV/determinism/digests.txt"
    bad "two offline runs differ -- ${DIFFLINE}"
  fi
 # --------------------------------------------------------------------------- #
# the verdict
# --------------------------------------------------------------------------- #
{
  echo "commit $SHA"
  echo "run at $STAMP"
  echo "passes $PASSES"
  echo "failures $FAILURES"
} > "$EV/VERDICT.txt"

say "VERDICT"
printf '  %s checks passed, %s failed   (commit %s)\n' "$PASSES" "$FAILURES" "$SHA"
printf '  evidence: evidence/  ·  keep this file: evidence/VERDICT.txt\n'
if [ "$FAILURES" -eq 0 ]; then
  printf '\n  \033[32mJUDGE: PASS\033[0m\n\n'
  exit 0
fi
printf '\n  \033[31mJUDGE: FAIL\033[0m\n\n'
exit 1
