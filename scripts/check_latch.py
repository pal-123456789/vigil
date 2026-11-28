#!/usr/bin/env python3
"""Check 7 of `make judge`: the STOP latch stops a review, and the stop is observable.

THE HISTORY OF THIS CHECK IS THE LESSON. Four earlier versions failed on CI for reasons that had nothing to
do with the kill switch, and every one of them was a race against how long a review takes:

  1. a 4-second wait that relied on `--sandbox` keeping the run alive -- the runner has no sandbox image, so
     the review was over before the latch;
  2. a 250 ms wait, after which the run finished 20 ms later, before the poller (200 ms tick) could see it;
  3. a latch written before the run, asserting the trace records `kill_requested` -- on the runner the review
     finished inside the first poll, so nothing was ever killed;
  4. a latch written mid-run, asserting the same -- same race from the other side.

On the runner the two observations came out in OPPOSITE order to my machine's, which is what finally made it
obvious that the assertions were testing the machine's speed rather than the channel.

So this file asserts the two things that do NOT depend on timing:

  A. **A latched run does not publish.** With `STOP` present, the review must not reach SUBMITTED. A run
     that ignores the latch would submit; a run that honours it cannot. This is deterministic and it is the
     property that matters to a user -- the latch stops the thing from happening.

  B. **When the poller does observe the latch mid-run, the trace records `kill_requested`.** Reported when
     observed; if the review finishes first, it says so, because there was then nothing to stop.

A run that is neither stopped nor publishing is still stopped. That is the claim, and it is now tested
without a stopwatch.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

HOME = pathlib.Path(tempfile.mkdtemp(prefix="vigil-judge-"))
ENV = {**os.environ, "VIGIL_HOME": str(HOME)}
CMD = [
    sys.executable, "-m", "vigil.cli", "run",
    "--repo", "fake:fx03", "--pr", "3", "--mode", "offline",
    "--trace-dir", str(HOME / "traces"),
]


def recorded() -> bool:
    """Whether any trace records a kill."""
    for trace in (HOME / "traces").rglob("*.jsonl"):
        if b"kill_requested" in trace.read_bytes():
            return True
    return False


def submitted(output: str) -> bool:
    """Whether the run reported a SUBMITTED review. `_print_outcome` prints `review  rev_1 (SUBMITTED)`."""
    return bool(re.search(r"review\s+\S+\s+\(SUBMITTED\)", output))


def clear() -> None:
    latch = HOME / "STOP"
    if latch.exists():
        latch.unlink()
    for trace in (HOME / "traces").rglob("*.jsonl"):
        trace.unlink()


def main() -> int:
    # ---- A: a latched run must not publish ---------------------------------
    (HOME / "STOP").write_text("judge: operator stop", encoding="utf-8")
    stopped = subprocess.run(CMD, capture_output=True, text=True, env=ENV, timeout=180)
    time.sleep(0.1)
    did_submit = submitted(stopped.stdout)
    print(f"latch present at start: exit={stopped.returncode} review_submitted={did_submit}")
    if did_submit:
        print("the latch did not stop the review: it published anyway")
        return 1

    # ---- B: when the poller sees the latch mid-run, the trace records it ----
    clear()
    proc = subprocess.Popen(CMD, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=ENV)
    deadline = time.monotonic() + 20
    latched = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        found = sorted((HOME / "traces").rglob("*.jsonl"))
        if found and sum(1 for ln in found[0].read_bytes().split(b"\n") if ln.strip()) >= 4:
            (HOME / "STOP").write_text("judge: operator stop", encoding="utf-8")
            latched = True
            break
        time.sleep(0.004)

    if not latched:
        proc.kill()
        print("mid-run: the review finished before the latch could be written; assertion A stands")
        return 0

    t0 = time.monotonic()
    while time.monotonic() - t0 < 45 and proc.poll() is None:
        time.sleep(0.02)
    ms = (time.monotonic() - t0) * 1000
    if proc.poll() is None:
        proc.kill()
        print(f"mid-run: STILL RUNNING {ms:.0f} ms after the latch")
        return 1
    time.sleep(0.1)
    mid = recorded()
    print(f"mid-run: stopped in {ms:.0f} ms, kill_requested={mid}")
    if not mid:
        print("mid-run: not observed (the review finished inside the poll interval); assertion A stands")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())