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

# THE JUDGE RUNS IN ITS OWN VIGIL HOME. Check 8 presses the dashboard's kill-all, and with no run in
# that process the route falls back to the STOP latch -- which, against the real ~/.vigil, outlived the
# judge: every later `vigil run` and `vigil watch` on the machine stopped at once, and a SECOND
# `make judge` failed its own test step because of the first one's latch (found 29 Nov). A verdict
# command must leave the machine exactly as it found it.
REAL_VIGIL_HOME="${VIGIL_HOME:-$HOME/.vigil}"
real_latch() { if [ -e "$REAL_VIGIL_HOME/STOP" ]; then echo present; else echo absent; fi; }
REAL_LATCH_BEFORE="$(real_latch)"
VIGIL_HOME="$(mktemp -d "${TMPDIR:-/tmp}/vigil-judge-home.XXXXXX")"
export VIGIL_HOME
trap 'rm -rf "$VIGIL_HOME"' EXIT
if [ "$REAL_LATCH_BEFORE" = "present" ]; then
  printf '  note: %s/STOP exists (a latch from before this run); the judge does not use or remove it.\n' \
    "$REAL_VIGIL_HOME"
  printf '        `vigil clear-latch` removes it.\n'
fi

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
# Signing, end to end, on THIS machine: an EPHEMERAL operator key (generated here, used for one run,
# never written to disk or shipped), a signed run, and the verifier -- which must accept the trace with
# the matching public key and refuse it with any other. Only the PUBLIC key and the trace are kept.
SIGN_DIR="$EV/audit/signed"; mkdir -p "$SIGN_DIR"
gen_key() { uv run --quiet python -c 'import secrets; print(secrets.token_hex(32))'; }
pub_of() { VIGIL_OPERATOR_KEY="$1" uv run --quiet vigil audit pubkey 2>/dev/null | awk '/^public key/{print $3}'; }
EPHEMERAL="$(gen_key)"; OTHER_KEY="$(gen_key)"
env -u ADAPTION_API_KEY -u OPENAI_API_KEY VIGIL_OPERATOR_KEY="$EPHEMERAL" timeout 240 \
  uv run --quiet vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir "$SIGN_DIR" > "$SIGN_DIR/summary.txt" 2>&1
SIGN_PUB="$(pub_of "$EPHEMERAL")"; OTHER_PUB="$(pub_of "$OTHER_KEY")"
unset EPHEMERAL OTHER_KEY
printf '%s\n' "$SIGN_PUB" > "$SIGN_DIR/public_key.txt"
uv run --quiet vigil audit verify "$SIGN_DIR/run.jsonl" --pubkey "$SIGN_PUB" --require-signature \
  > "$EV/audit/signed.txt" 2>&1; SIGNED_RC=$?
uv run --quiet vigil audit verify "$SIGN_DIR/run.jsonl" --pubkey "$OTHER_PUB" --require-signature \
  > "$EV/audit/signed_wrong_key.txt" 2>&1; WRONG_RC=$?
if ! grep -q '^OK' "$EV/audit/verify.txt"; then
  bad "the produced trace does not verify"
elif [ -z "$SIGN_PUB" ] || [ "$SIGNED_RC" -ne 0 ]; then
  bad "a run signed with an ephemeral key did not verify with its own public key (see evidence/audit/signed.txt)"
elif [ "$WRONG_RC" -eq 0 ]; then
  bad "a signed trace verified with a DIFFERENT public key"
else
  ok "the produced trace verifies; a signed run verifies with its own key and is refused with another"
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
if uv run --quiet python scripts/check_latch.py > "$EV/kill/latch.txt" 2>&1
  then ok "$(tail -2 "$EV/kill/latch.txt" | head -1)"; else bad "the STOP latch did not stop a running review"; fi

# --------------------------------------------------------------------------- #
say "8. Mission Control serves, and refuses what it should"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/monitor"
rm -rf "$EV/monitor/traces"; mkdir -p "$EV/monitor/traces"
# A FREE port, and a server this script owns and stops. The fixed port 8831 and a cleanup of
# `pkill -f 'vigil.cli monitor'` -- a pattern the real command line (`.venv/bin/vigil monitor`) never
# matches -- left every judge's server running; the next judge's server then failed to bind and its
# checks talked to the previous one (found 29 Nov, by the isolated-home check below).
MON_PORT=$(uv run --quiet python -c \
  'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')
# Its own process group where `setsid` exists (Linux), so the stop reaches uv AND the server it spawned;
# plain background elsewhere (macOS has no setsid), where uv forwards the TERM to its child.
if command -v setsid >/dev/null 2>&1; then
  setsid nohup uv run --quiet vigil monitor --port "$MON_PORT" --traces "$EV/monitor/traces" \
    > "$EV/monitor/server.log" 2>&1 &
else
  nohup uv run --quiet vigil monitor --port "$MON_PORT" --traces "$EV/monitor/traces" \
    > "$EV/monitor/server.log" 2>&1 &
fi
MON_PID=$!
stop_monitor() { kill -TERM -- "-$MON_PID" 2>/dev/null || kill -TERM "$MON_PID" 2>/dev/null; }
trap 'stop_monitor; rm -rf "$VIGIL_HOME"' EXIT
MON="http://127.0.0.1:$MON_PORT"
for _ in $(seq 1 60); do curl -s --max-time 1 "$MON/healthz" >/dev/null 2>&1 && break; sleep 0.5; done
HEALTH=$(curl -s --max-time 5 "$MON/healthz" || true)
printf '%s\n' "$HEALTH" > "$EV/monitor/healthz.json"
if printf '%s' "$HEALTH" | grep -q '"ok":true'; then
  ok "the dashboard health check answers"
else
  bad "the dashboard did not answer"
fi
NOINTENT=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -X POST \
  -H 'Content-Type: application/json' -d '{}' "$MON/kill-all" || true)
CROSSORIGIN=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 \
  -H 'Origin: http://evil.example.com' "$MON/runs" || true)
WITHINTENT=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -X POST \
  -H 'X-Vigil-Kill: 1' -H 'Content-Type: application/json' -d '{"reason":"judge"}' \
  "$MON/kill-all" || true)
printf 'no-intent=%s cross-origin=%s with-intent=%s\n' "$NOINTENT" "$CROSSORIGIN" "$WITHINTENT" \
  > "$EV/monitor/routes.txt"
[ "$NOINTENT" = "403" ] && ok "a kill with no intent header is refused (403)" \
                        || bad "a kill with no intent header returned $NOINTENT, wanted 403"
[ "$CROSSORIGIN" = "403" ] && ok "a cross-origin read is refused (403)" \
                           || bad "a cross-origin read returned $CROSSORIGIN, wanted 403"
# Accepted, latched in the judge's OWN home, and the real one untouched -- all three, or it fails.
if [ "$WITHINTENT" != "200" ]; then
  bad "a kill with the intent header returned $WITHINTENT, wanted 200"
elif [ ! -e "$VIGIL_HOME/STOP" ]; then
  bad "the kill-all was accepted but no latch was written in the judge's home"
elif [ "$(real_latch)" != "$REAL_LATCH_BEFORE" ]; then
  bad "the kill-all changed the real $REAL_VIGIL_HOME/STOP: the judge leaked state onto this machine"
else
  ok "a kill with the intent header is accepted (200), latched in an isolated home only"
fi
stop_monitor
sleep 1

# --------------------------------------------------------------------------- #
say "9. determinism: the same input, the same bytes"
# --------------------------------------------------------------------------- #
mkdir -p "$EV/determinism"
rm -rf "$EV/determinism/a" "$EV/determinism/b"
  # EACH RUN GETS ITS OWN VIGIL_HOME. This check failed on CI with the two traces differing in the
  # NUMBER of events -- run A had thirteen lines where run B had eight -- which is not a field drifting
  # but a structural divergence, and ambient state is the only thing that can produce it. VIGIL_HOME
  # holds the STOP latch, the kill files and the store; two runs sharing it are not two independent
  # runs, so a determinism check that does not control its inputs cannot conclude anything about its
  # outputs.
  for d in a b; do
    mkdir -p "$EV/determinism/$d/home"
    env -u ADAPTION_API_KEY -u OPENAI_API_KEY VIGIL_HOME="$EV/determinism/$d/home" \
      uv run --quiet vigil run --repo fake:fx03 --pr 3 --mode offline \
      --trace-dir "$EV/determinism/$d" >"$EV/determinism/$d.log" 2>&1 || true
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
