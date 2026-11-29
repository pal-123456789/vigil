#!/usr/bin/env bash
# Regenerate site/data/* from this repository, at whatever commit is checked out.
#
#   ./site/_tools/refresh.sh
#   node site/verify_chain.mjs          # must still say PASS
#
# Nothing in this script writes outside /tmp and site/data/. `make judge` is deliberately run
# in a throwaway copy of the repository, because it writes evidence/ and this site does not
# own that directory.
set -euo pipefail

export PATH="/home/lenovo/.local/bin:$PATH"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RAW=/tmp/vigil-site-raw
COPY=/tmp/vigil-site-judge

cd "$REPO"
echo "repo   $REPO"
echo "commit $(git rev-parse --short HEAD)"

rm -rf "$RAW"
mkdir -p "$RAW"

capture() { # capture <file> <label> <command...>
  local file="$RAW/$1" label="$2"
  shift 2
  echo "  capturing $label"
  { "$@" 2>&1 || true; } > "$file"
  echo "EXIT=${PIPESTATUS[0]}" >> "$file"
}

echo "== the judged path =="
capture score.txt         "vigil score --mode offline"   uv run --quiet vigil score --mode offline
# make_data.py publishes cmd-score-replay.txt from this file; the capture was missing, so a refresh failed.
capture score_replay.txt  "vigil score --mode replay"    uv run --quiet vigil score --mode replay
capture eval.txt          "vigil eval --no-ablations"    uv run --quiet vigil eval --no-ablations
capture eval_full.txt     "vigil eval (with ablations)"  uv run --quiet vigil eval
capture policy.txt        "vigil policy show"            uv run --quiet vigil policy show
capture fixtures.txt      "vigil fixtures list"          uv run --quiet vigil fixtures list
capture fixverify.txt     "vigil fixtures verify"        uv run --quiet vigil fixtures verify
capture democheck.txt     "vigil demo check"             uv run --quiet vigil demo check

echo "== the review, its shadow, and the trace it seals =="
rm -rf /tmp/sitetrace /tmp/vigil-shadow
capture run.txt           "vigil run (replay, fx03)" uv run --quiet vigil run --repo fake:fx03 --pr 3 \
                            --mode replay --trace-dir /tmp/sitetrace
cp /tmp/sitetrace/run.jsonl "$RAW/run.jsonl"
capture shadow.txt        "vigil run --shadow"       uv run --quiet vigil run --repo fake:fx03 --pr 3 \
                            --mode replay --shadow --trace-dir /tmp/vigil-shadow

echo "== the grounding gate and the tampered trace, from scripts/demo_shots.py =="
capture shots.txt         "scripts/demo_shots.py"        uv run --quiet python scripts/demo_shots.py

echo "== make judge, in a copy, because it writes evidence/ =="
rm -rf "$COPY"
mkdir -p "$COPY"
git ls-files -z | tar --null -T - -cf - | (cd "$COPY" && tar xf -)
cp -a .git "$COPY/.git"
(
  cd "$COPY"
  uv sync --frozen >/dev/null 2>&1
  capture judge2.txt      "make judge"            make judge
  capture democheck2.txt  "vigil demo check at HEAD" uv run --quiet vigil demo check
)

echo "== site/data =="
uv run --quiet python site/_tools/make_data.py
node site/verify_chain.mjs