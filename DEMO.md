<div align="center">

# DEMO.md

**The demo video package: what to record, in what order, and how to check the take.**

[← README](README.md) · [Shot list](docs/demo/SHOTLIST.md) · [Takes](docs/demo/TAKES.md) · [RUBRIC](docs/RUBRIC.md) · [JUDGE](docs/JUDGE.md) · [Docs index](docs/README.md)

</div>

---

> **The submitted video:** <https://youtu.be/3lBGtPPBf9g> (3 minutes: ten slides with narration, then one minute of live output).

Everything here is a command I have run and seen work. Where a number appears, it came from a real
run, not from an estimate.

**Target: 3 minutes.** The scoring rubric rewards a demo that shows the agent *doing the work* and
being *stopped*, over one that shows slides. So the video is mostly terminal.

---

## 1. Before you record (5 minutes)

```bash
# clean slate, so no stale trace confuses the live view
rm -rf ~/vigil-demo && mkdir -p ~/vigil-demo/traces
cd ~/src/vigil
uv sync --frozen          # ~22 s
uv run vigil doctor
```

`doctor` should end with `ready`. If it warns about the llm key that is **fine and worth showing** —
offline needs none.

Have two terminals open:

| Terminal | Purpose |
|---|---|
| **A** | `vigil monitor` — leave it running, this is the dashboard |
| **B** | where the runs happen |

> **Important:** do not start the monitor before clearing the trace directory, or it will show a
> previous run. Order: clear traces → start monitor → run.

---

## 2. The shot list (3:00 total)

| # | Time | On screen | Spoken |
|---|---|---|---|
| 1 | 0:00–0:18 | Title card | The hook |
| 2 | 0:18–0:40 | `vigil run` producing a review | What it is |
| 3 | 0:40–1:05 | Terminal A: the live dashboard | Live monitoring |
| 4 | 1:05–1:30 | `--sandbox` running the suite in the box | Verification you can trust |
| 5 | 1:30–1:55 | The grounding gate rejecting an invented finding | Why you can trust the model |
| 6 | 1:55–2:20 | `vigil kill` + the latch | The kill switch |
| 7 | 2:20–2:45 | `vigil audit verify`, tamper demo | The audit trail |
| 8 | 2:45–3:00 | Trap Pack + closing card | Honesty |

---

## 3. The commands, in order

### Shot 2 — a review (0:18)

```bash
cd ~/src/vigil
uv run vigil run --repo fake:fx03 --pr 3 --mode replay \
  --trace-dir ~/vigil-demo/traces
```

Output on screen (this is real):

```
findings    3  (1 critical, 1 high, 1 low)
  high     src/app/users.py:12  SQL built by string concatenation
  critical src/app/users.py:12  SQL injection via string concatenation of user input
  low      src/app/users.py:17  is_admin raises AttributeError on None or non-dict user
review      rev_1 (SUBMITTED)
degraded    verify
  the tests were NOT run in a sandbox; the review says so
status      done
run         r_86d12953dd4174b8
events      49
chain       ok
sealed      yes
reasons     verify
```

**Say the important part out loud:** one finding came from a deterministic analyzer, two from the
live model, and *all three are anchored to a real line*. Then point at `degraded verify` — the tool
says what it did not do.

### Shot 3 — live monitoring (0:40)

Terminal A, **before** the run:

```bash
cd ~/src/vigil
uv run vigil monitor --port 8700 --traces ~/vigil-demo/traces
```

Open **http://127.0.0.1:8700** — dark dashboard, `KILL ALL` in the header.

Terminal B, while the browser is visible:

```bash
uv run vigil run --repo fake:fx03 --pr 3 --mode replay --trace-dir ~/vigil-demo/traces
```

The dashboard fills in within about a second: the run appears in the left list with its phase and
status, and the feed shows each event as it lands.

> The run finishes faster than the eye. To hold it on screen for the camera, run it with the sandbox
> instead (Shot 4) — that takes about 60 s, which films well.

### Shot 4 — the sandbox (1:05)

```bash
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --sandbox --tree "$PWD" \
  --trace-dir ~/vigil-demo/sandbox
```

First line printed:

```
sandbox    DockerSandbox (ok) - isolated
```

Then the run takes about a minute because **it is running the project's own 364 tests inside a
container** with `--network none --read-only --user 1000:1000 --cap-drop ALL` and the tree mounted
read-only. Worth a beat of silence here.

To show the isolation is real, in another terminal:

```bash
docker run --rm --network none --read-only --user 1000:1000 --cap-drop ALL \
  --security-opt no-new-privileges --memory 768m --cpus 2 --init \
  vigil/sandbox-py:0.1 python -c "
import socket
socket.create_connection(('1.1.1.1', 53), 3)"
```

It fails. That is the point.

### Shot 5 — the grounding gate (1:30)

This is the strongest 25 seconds in the demo: **a model finding that cannot be proved is refused.**
One command runs both this and the tamper demo:

```bash
uv run python scripts/demo_shots.py
```

Expected output (verbatim from a real run):

```
SHOT 5 - the grounding gate
  quoting a real added line at RIGHT line 7:
    'return connect().query("SELECT * FROM users WHERE email = ?", ...)'

  a quote that IS in the diff    -> KEPT
  an INVENTED quote              -> REJECTED (quote_not_found)
  a line not in the diff         -> REJECTED (line_not_in_diff)
  a file not in the diff         -> REJECTED (outside_diff)
  no quote at all                -> REJECTED (no_evidence)
```

**The line to say:** a model will report a problem on a line that does not exist, quoting text that
is not there. Every one of those is a comment a human has to disprove — so a model finding is kept
only when the diff can *prove* it: the file, the line, and the quote.

### Shot 6 — the kill switch (1:55)

Start a slow run (the sandbox run from Shot 4, or a fresh one):

```bash
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --sandbox --tree "$PWD" \
  --trace-dir ~/vigil-demo/kill & sleep 5
```

Then, from the CLI:

```bash
uv run vigil kill --all --reason "demo: operator stop"
uv run vigil kill --latch --reason "demo: emergency"
uv run vigil clear-latch
```

And the same thing from the browser: press **KILL ALL** on the dashboard, or

```bash
curl -s -X POST -H 'X-Vigil-Kill: 1' -H 'Content-Type: application/json' \
  -d '{"reason":"demo"}' http://127.0.0.1:8700/kill-all
```

Show that a request **without** the header is refused:

```bash
curl -s -X POST http://127.0.0.1:8700/kill-all ; echo
```

```
{"detail":"missing X-Vigil-Kill header or bearer token"}
```

**Say:** the kill switch is four channels — CLI, dashboard, `POST /kill`, and
`touch ~/.vigil/STOP` — because a stop that needs a working HTTP client is not a stop you can rely
on. Current calls are cancelled, nothing new starts.

### Shot 7 — the audit trail (2:20)

```bash
uv run vigil audit verify ~/vigil-demo/traces/run.jsonl
```

```
OK  /home/lenovo/vigil-demo/traces/run.jsonl
events  49
head    7df3f799ac6a288ca8f08f3a11acb49d6a884bddac67d7a7a883e35049320cb0
sealed  yes
```

The same script tampers with one event and verifies again — this is the moment that proves the chain
is real:

```
  pristine trace:
    OK  /tmp/vigil-demo-xxxx/run.jsonl
    events  49
    head    f8a029759951c1c4ca19f7eb55380463ae3497edf36e0cf9ec3cb85f8047040a
    sealed  yes

  changing event 1 (run_start): phase 'INIT' -> 'TAMPERED'

  tampered trace:
    BROKEN  /tmp/vigil-demo-xxxx/tampered.jsonl
    events  0
    head    847e4febfe1c429a14d7a66675ec721211b2e9487306986f7c1060f8d80766db
    sealed  no
    first bad seq 0
    reason        line 0: hash mismatch (content was altered)
  exit code: 1
```

**Say:** every event is chained to the previous one and the head is signed. Change a single byte and
`verify` says so, by name and by position, and exits non-zero.

> A note on the tamper demo, because it is easy to get wrong: change a field that is **hashed**. An
> earlier version of this demo edited a byte that was not part of the hash, `verify` correctly said
> `OK`, and the demo would have shown the opposite of what it claimed.

### Shot 8 — honesty (2:45)

```bash
uv run python scripts/trap_pack.py
```

```
20 cases: {'flagged': 14, 'held (marker found)': 5, 'held': 1}
```

**Say the thing most teams will not:** the answer key is deliberately *not* in the repository, so
these are observations rather than a claimed score. The run also records what it could **not** do —
`degraded verify` when there was no sandbox — because a reviewer who trusts a tool that overstates
itself is worse off than one with no tool.

---

## 4. ElevenLabs script (read it plainly; ~430 words ≈ 2:55 at a calm pace)

> **[0:00 — title card: "Vigil — an autonomous PR reviewer that never merges"]**
>
> An AI reviewer that posts comments is easy to build. One you can *trust* is not — because the hard
> part is not finding problems, it is proving them, and stopping when it should.
>
> **[0:18 — the run]**
>
> Vigil reads a pull request, screens it for prompt injection, analyses it, runs the tests in a
> sandbox, and posts exactly one review. It never merges — there is no merge tool, and no code path
> that pushes.
>
> Here it found three problems: one from an ordinary rule, and two from a live model. Every one is
> anchored to a real line. And notice this line — `degraded verify`. It is telling you it did *not*
> run the tests in isolation. A tool that says what it did not do is a tool you can trust about what
> it did.
>
> **[0:40 — the dashboard]**
>
> This is Mission Control, watching a run in a *different process*. The two share no memory — they
> share the trace file, which is written first precisely so this works. Phases, tool calls, cost,
> and every kill channel, live.
>
> **[1:05 — the sandbox]**
>
> When it can, Vigil runs your tests inside a hardened container: no network, read-only filesystem,
> non-root, and the code under test mounted read-only, so a test cannot modify what it is testing.
> That is the whole project's own test suite running in there.
>
> **[1:30 — the grounding gate]**
>
> This is the part that matters most. A model will happily report a problem on a line that does not
> exist, quoting text that is not there. So a model finding is kept only when the diff can *prove*
> it — the file, the line, and the quote. Here a real quote is kept, and an invented one is
> rejected, with a reason, on the record. Nine findings proposed, nine accounted for: kept, or
> rejected, never quietly dropped.
>
> **[1:55 — the kill switch]**
>
> One action stops everything, through any of four channels — the CLI, the dashboard, an HTTP route,
> or simply a file. In-flight calls are cancelled rather than abandoned, and each answer says exactly
> what it did.
>
> **[2:20 — the trace]**
>
> Every event is hash-chained to the one before it, and the head is signed. `vigil audit verify`
> checks that in one command. Change a single byte — and it tells you.
>
> **[2:45 — closing]**
>
> And the part I am proudest of: Vigil records what it could not do. The trap-pack answer key is
> deliberately absent from the repository, so our numbers are observations, not claims. Guardrails,
> live monitoring, a kill switch, and an audit trail — all four enforced in code, not in a prompt.
>
> Vigil. It reviews, it proves, and it never merges.

---

## 5. Optional: the real GitHub moment

Only if you have set up the bot account and the playground repo. Otherwise skip it — the fake-forge
path above is honest and needs no credentials.

```bash
uv run vigil run --repo <owner>/vigil-playground --pr 1 --mode live
```

---

## 6. Recording checklist

- [ ] Terminal font large enough to read on a phone (16 pt+)
- [ ] Dark theme (the dashboard is dark)
- [ ] Trace directory cleared **before** starting the monitor
- [ ] Browser zoomed so the dashboard fills the frame
- [ ] The tamper demo rehearsed once — `sed -i` line numbers depend on the trace
- [ ] Silence notifications
- [ ] One full rehearsal end to end before recording

**Do not** claim a number that is not on screen. Every figure in this script came from a real run,
and a judge who checks will find it.
