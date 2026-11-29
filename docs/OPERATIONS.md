<div align="center">

# OPERATIONS.md

**Install it, configure it, run it unattended, watch it, stop it, recover it.**

[← README](../README.md) · [RUBRIC](RUBRIC.md) · [ARCHITECTURE](ARCHITECTURE.md) · [JUDGE](JUDGE.md) · [SAFETY](../SAFETY.md) · [Docs index](README.md)

</div>

---

This is the operator's runbook. Every flag below is copied from `vigil <command> --help` at this commit,
and every setting in the [reference](#7-settings-reference) is checked against `src/vigil/config.py` by
`make docs-check`. A setting added to the code without a row here fails the build.

## Contents

1. [Requirements](#1-requirements)
2. [Install and verify](#2-install-and-verify)
3. [How configuration is resolved](#3-how-configuration-is-resolved)
4. [Run modes](#4-run-modes)
5. [Deploying it](#5-deploying-it) · [one review](#51-one-review) · [the watcher](#52-the-watcher-polling) · [the webhook](#53-the-webhook-push) · [as a service](#54-as-a-long-running-service)
6. [Day-2 operations](#6-day-2-operations) · [monitor](#61-watch-it) · [stop](#62-stop-it) · [recover](#63-recover-after-a-crash) · [audit](#64-audit-a-run) · [failed writes](#65-failed-writes) · [fault drills](#66-fault-drills)
7. [Settings reference](#7-settings-reference)
8. [Troubleshooting](#8-troubleshooting)

---

## 1. Requirements

| | Needed for | Notes |
|---|---|---|
| Linux, macOS or WSL2 | everything | developed and judged on Ubuntu under WSL2 |
| [`uv`](https://docs.astral.sh/uv/) | everything | installs the locked environment, including Python |
| `git` | cloning | — |
| Docker | running a PR's tests in the sandbox | optional: without it the review says the tests were **not run** |
| A GitHub token | **posting** to a real repository | optional: without it, `--shadow` reviews public PRs and writes nothing |
| A model key | `--mode live` | optional: `offline` and `replay` need none |

## 2. Install and verify

```bash
git clone https://github.com/pal-123456789/vigil && cd vigil
uv sync --frozen            # the exact locked environment
uv run vigil doctor         # one screen: what is ready, what is missing, and whether that matters
make judge                  # optional: nineteen checks, ~50 s, evidence/ written
```

`vigil doctor` reports **ready** with no key and no Docker. It marks the missing ones as warnings, not
failures, because the default path needs neither.

## 3. How configuration is resolved

```mermaid
flowchart LR
    E["process environment"] -->|wins| S(("Settings<br/>(frozen)"))
    D[".env in the working dir<br/>(never overrides the environment)"] --> S
    F["built-in defaults"] --> S
    S --> R["the run"]
    T[".vigil.toml at the PR's BASE sha<br/>(lower-only, fail-closed)"] -->|can only tighten| R
```

* **Operator settings** are environment variables, read once into a frozen `Settings` object. A `.env`
  file fills in only what the environment leaves unset. A malformed value is refused at startup, and the
  error names the field but never echoes the value.
* **Secrets** are `SecretStr`. They reach logs, events and traces only as presence booleans. The trace
  is redacted *before* it is hashed, so verifying a trace never needs a secret.
* **Key files**, as an alternative to variables: `~/.config/vigil/adaption.key` (the model key) and
  `~/.config/vigil/operator.key` (the trace-signing key, made by `vigil audit keygen`). Both must be
  mode `600`, or they are refused.
* **Per-repository policy** lives in `.vigil.toml`, read at the pull request's **base** commit, so a PR
  cannot loosen its own review. It can only *lower* limits (comment cap, size caps, budget,
  `[paths] ignore`, `[review] max_comments_per_file`, `min_severity_inline`). A file that doesn't parse
  fails closed, and the run records `config_loaded{fail_closed: true}`.

## 4. Run modes

| Mode | Model | Network | Cost | Deterministic | Use it for |
|---|---|---|---|---|---|
| `offline` | none: the analyzers only | none | $0.00 | **yes**, byte for byte | CI, judging, demos |
| `replay` | recorded answers (cassettes) | none | $0.00 | **yes** | showing model findings without a key |
| `live` | the configured provider | yes | provider rates | no | real reviews |

Add **`--shadow`** to any of them and the forge is replaced by one that *cannot* write. You see the exact
review, inline comments and statuses, and nothing is posted.

## 5. Deploying it

### 5.1 One review

```bash
uv run vigil run --repo owner/name --pr 42 --mode offline --shadow     # preview, no token needed (public repo)
GITHUB_TOKEN=... uv run vigil run --repo owner/name --pr 42 --durable  # post it, once per head
```

| Flag | Meaning |
|---|---|
| `--repo` | `owner/name`, or `fake:<fixture>` for the bundled corpus (default `fake:fx03`) |
| `--pr` | pull-request number |
| `--mode` | `offline` · `replay` · `live` (default `offline`) |
| `--head-sha` | pin the head; a head that moves mid-run aborts the run (`head_moved`) |
| `--shadow` | compose everything, write nothing |
| `--durable` | record the run in `$VIGIL_HOME/vigil.db`: checkpoints, the effects ledger, one review per head, the daily budget, resumable |
| `--sandbox` / `--tree` | run the PR's tests in the hardened container, against a checkout |
| `--trace-dir`, `--json` | where the trace goes; machine-readable summary |

### 5.2 The watcher (polling)

```bash
GITHUB_TOKEN=... uv run vigil watch --repo owner/name --mode live --interval 60
```

It polls the open pull requests, reviews each new head once, and runs **durably**: a restarted watcher
refuses a head already on record, and it first **resumes runs whose process died** before it takes new
work. Bound a session with `--max-runs N` or `--max-wall-s S`. Without `--repo` it polls the bundled
fixtures (`--fixtures fx03,fx04,fx05`), which is the keyless demo.

### 5.3 The webhook (push)

```bash
export GITHUB_WEBHOOK_SECRET=...           # or VIGIL_WEBHOOK_SECRET, the default --secret-var
export VIGIL_ALLOWED_REPOS=owner/name      # anything else gets 403
uv run vigil serve-webhook --host 127.0.0.1 --port 8788 --mode live
```

On GitHub, go to **Settings → Webhooks → Add webhook**: payload URL from your reverse proxy, content type
`application/json`, the same secret, and the **Pull requests** event.

What the endpoint enforces, in order:

| Check | Refusal |
|---|---|
| Body over `VIGIL_WEBHOOK_MAX_BYTES` | `400 body too large` |
| HMAC-SHA256 over the **raw bytes**, constant-time compare; the previous secret is accepted during rotation | `401` |
| A repeated `X-GitHub-Delivery`, so a captured request can't trigger twice | `401 duplicate` |
| Repository not in `VIGIL_ALLOWED_REPOS` (when the list is set) | `403` |
| Per-user and per-repository rate limits | `429 rate limit` |
| Queue full (`VIGIL_QUEUE_MAX`), bounded workers | `429 queue full`, never buffered without limit |

**No secret configured means it accepts nothing.** There is no permissive development mode.

**Rotating the secret without dropping events:** set the new value in `GITHUB_WEBHOOK_SECRET` and the
old one in `VIGIL_WEBHOOK_SECRET_PREVIOUS`, restart, update GitHub, then remove the previous one.

### 5.4 As a long-running service

A minimal systemd unit for the watcher. The same shape works for `serve-webhook`:

```ini
# /etc/systemd/system/vigil-watch.service
[Unit]
Description=Vigil pull-request reviewer (watcher)
After=network-online.target

[Service]
WorkingDirectory=/opt/vigil
EnvironmentFile=/etc/vigil/vigil.env          # GITHUB_TOKEN, ADAPTION_API_KEY, VIGIL_* -- mode 600
ExecStart=/usr/local/bin/uv run vigil watch --repo owner/name --mode live --interval 60
Restart=on-failure
RestartSec=10
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/opt/vigil/traces /var/lib/vigil
Environment=VIGIL_HOME=/var/lib/vigil

[Install]
WantedBy=multi-user.target
```

`Restart=on-failure` is safe because the store makes restarts idempotent. A head already reviewed is
refused, and a crashed run is resumed, not repeated.

## 6. Day-2 operations

### 6.1 Watch it

```bash
uv run vigil monitor                  # Mission Control on http://127.0.0.1:8700 (VIGIL_MONITOR_PORT)
uv run vigil runs                     # the durable history: status, attempt, cost, lease
uv run vigil runs --stale             # runs whose process died
```

Mission Control shows each run's phase, tool calls, policy decisions and cost live over SSE, with badges
for mode, review state, sealed and key kind. **Verify chain** recomputes a trace's hash chain on the
server. It binds loopback only, kill routes require an intent header, and cross-origin requests are
refused. Publish it through an authenticating proxy if you need it elsewhere; never by binding `0.0.0.0`.

### 6.2 Stop it

| Want | Do |
|---|---|
| Stop one run | `uv run vigil kill <run_id>` or the run's **KILL** button |
| Stop everything now | `uv run vigil kill --all` or **KILL ALL** |
| Stop everything **and** keep new runs from starting | `uv run vigil kill --all --latch` (writes `~/.vigil/STOP`) |
| Allow runs again | `uv run vigil clear-latch` |
| Wait until it has actually exited | add `--wait` |

A kill is checked before every tool call, retry and backoff sleep. A run killed after staging its review
**withdraws** the pending review (`discard_review`, policy rule `R-DISCARD`) and ends `aborted`. The trace
records `kill_requested`, `cancelled`, `compensation_write`, `review_discarded` and
`run_end{status:"aborted"}`. A kill from another process is a request: the run picks it up within 200 ms.

The agent also **stops itself**. More policy denials in one run than `VIGIL_MAX_DENIALS` fires the kill
switch with reason `policy_denials>N` (`auto_anomaly`), because a run that keeps asking for what it may
not do is not a run to let continue.

### 6.3 Recover after a crash

```bash
uv run vigil resume --stale           # every durable run whose lease expired
uv run vigil resume r_0123abcd...     # one run
```

Resume verifies the newest checkpoint's digest, reopens the **same** trace (cutting a torn last line and
recording `trace_repaired`), restores the budget snapshot so it cannot spend twice, and writes
`run_resumed{from_phase, attempt}`. A write the crashed attempt finished is skipped. A write left `pending`
(in doubt) is **reconciled** with the forge, never repeated. A run whose lease is still live belongs to a
process that is still working, and is refused.

### 6.4 Audit a run

```bash
uv run vigil audit verify traces/<run>.jsonl                       # integrity
uv run vigil audit keygen                                          # once: ~/.config/vigil/operator.key
uv run vigil audit pubkey                                          # publish this value
uv run vigil audit verify traces/<run>.jsonl --pubkey <KEY> --require-signature   # authorship too
```

`OK` means every hash recomputes and the seal matches. `BROKEN` names the first bad sequence number and
exits 1, and so does an event appended after the seal. Digests use the **`vigil-canon/2`** profile.

### 6.5 Failed writes

```bash
uv run vigil outbox list              # reviews whose POST failed, and why
uv run vigil outbox flush             # retry, with the same idempotency key
```

An item that runs out of attempts is kept and reported, never deleted.

### 6.6 Fault drills

`VIGIL_CHAOS` injects deterministic faults into a real run. Use it to rehearse an outage before it
happens:

```bash
VIGIL_CHAOS=llm:permanent@0 uv run vigil run --mode replay        # the model is down for the whole run
VIGIL_CHAOS=llm@1x2         uv run vigil run --mode replay        # two transient blips, then recovery
VIGIL_CHAOS=forge.get_pr:ratelimit uv run vigil run               # a throttled forge
```

The grammar is `target[:kind][@nth[xcount]]`, comma-separated. `target` is `llm` or
`forge.<method>`. `kind` is `transient` (default), `ratelimit` or `permanent`. `nth` is the first
failing call, or `0` for every call. A malformed spec is refused before the run starts, and an injected
run records `chaos_active` in its reasons, so a drill is never mistaken for a real outage.

## 7. Settings reference

Every setting the code declares, with its default. Names are environment variables. Limits are
**lower-only** where noted: an override can tighten them, never widen them.

### Runtime

| Variable | Default | What it does |
|---|---|---|
| `VIGIL_MODE` | `replay` | `offline` · `replay` · `live`, when a command is not given `--mode` |
| `VIGIL_FORGE` | `fake` | `fake` (bundled fixtures) or `github` |
| `VIGIL_HOME` | `~/.vigil` | state: `vigil.db`, the `STOP` latch, kill files, recorded cassettes |
| `VIGIL_TRACE_DIR` | `traces` | where traces are written |
| `VIGIL_FIXED_CLOCK` | `false` | force the fixed clock (`offline` and `replay` always use it) |
| `VIGIL_LOG_LEVEL` | `INFO` | log verbosity for every command |
| `VIGIL_CHAOS` | *(empty)* | fault drill spec, see [6.6](#66-fault-drills) |

### Model

| Variable | Default | What it does |
|---|---|---|
| `ADAPTION_API_KEY` | — | the model key (or `~/.config/vigil/adaption.key`, mode 600) |
| `ADAPTION_BASE_URL` | `https://api.prod.adaptionlabs.ai/api/v1` | OpenAI-compatible endpoint; only its host is ever logged |
| `VIGIL_MODEL_ANALYZE` | `glm-5.3-flash` | the model for the `analyze` purpose |
| `VIGIL_MODEL_FAST` | `glm-5.3-flash` | plan, classify, summarize, question, repair |
| `VIGIL_MODEL_DEEP` | `glm-5.3-flash` | the second-look purposes: critique, diagnose |

### Forge and webhook

| Variable | Default | What it does |
|---|---|---|
| `GITHUB_TOKEN` | — | GitHub REST token; needs pull-request write to post. Absent: read-only, use `--shadow` |
| `GITHUB_WEBHOOK_SECRET` | — | HMAC secret; **with none, the webhook accepts nothing** |
| `VIGIL_WEBHOOK_SECRET_PREVIOUS` | — | the old secret, accepted during a rotation |
| `VIGIL_ALLOWED_REPOS` | *(all)* | comma-separated `owner/name` allow-list for the webhook; others get 403 |
| `VIGIL_MONITOR_PORT` | `8700` | Mission Control's loopback port |
| `VIGIL_QUEUE_MAX` | `20` | webhook queue bound; beyond it, deliveries are refused |
| `VIGIL_WEBHOOK_MAX_BYTES` | `5242880` | largest accepted body (5 MiB, also the ceiling); larger is refused |
| `VIGIL_RATE_USER_PER_HOUR` | `10` | reviews one user can trigger per hour (429 beyond) |
| `VIGIL_RATE_USER_PER_DAY` | `50` | and per day |
| `VIGIL_RATE_REPO_PER_HOUR` | `60` | reviews per repository per hour |

### Budget and limits (per run unless stated)

| Variable | Default | What it does |
|---|---|---|
| `VIGIL_BUDGET_USD` | `0.50` | cost cap for one run, charged at **proposal** |
| `VIGIL_DAILY_BUDGET_USD` | `5.00` | durable runs: refused once today's spend reaches it; a run may spend only what is left |
| `VIGIL_MIN_RUN_USD` | `0.05` | durable runs: not started when less than this is left of today's budget |
| `VIGIL_MAX_STEPS` | `60` | state-machine steps |
| `VIGIL_MAX_TOOL_CALLS` | `80` | tool calls, including refused ones |
| `VIGIL_RESERVE_TOOL_CALLS` | `6` | calls held back so the summary and a compensation can always run |
| `VIGIL_MAX_LLM_CALLS` | `30` | model calls |
| `VIGIL_MAX_TOKENS_IN` | `300000` | prompt tokens |
| `VIGIL_MAX_TOKENS_OUT` | `60000` | completion tokens |
| `VIGIL_MAX_SANDBOX_S` | `300` | seconds of sandboxed test execution |
| `VIGIL_MAX_COMMENTS` | `12` | inline comments in one review |
| `VIGIL_MAX_PUSHES` | `1` | a push cap; there is no push path, so it never binds |
| `VIGIL_MAX_WALL_S` | `600` | wall-clock seconds for one run |
| `VIGIL_KILL_GRACE_S` | `5` | how long a cancelled tool handler gets to settle before it is abandoned |
| `VIGIL_MAX_PARALLEL` | `4` | read calls dispatched concurrently |
| `VIGIL_MAX_CONCURRENT_RUNS` | `1` | review workers; the effective cap is the smaller of this and `VIGIL_MAX_RUNS` |
| `VIGIL_MAX_RUNS` | `2` | see above |
| `VIGIL_MAX_DENIALS` | `8` | policy denials in one run before it **kills itself** (`auto_anomaly`); lower-only |
| `VIGIL_MAX_CHANGED_LINES` | `2000` | a larger diff escalates instead of being half-reviewed |
| `VIGIL_MAX_FILES` | `100` | the same, for changed files |

### Durable store

| Variable | Default | What it does |
|---|---|---|
| `VIGIL_DB_BUSY_MS` | `5000` | SQLite busy timeout; a lock not taken in time surfaces as `StoreBusy` |
| `VIGIL_DURABILITY` | `process` | `process` (`synchronous=NORMAL`) or `power` (`FULL`, survives power loss) |
| `VIGIL_LEASE_S` | `10` | how long a run owns itself without renewing; after that `resume --stale` may take it |
| `VIGIL_LEASE_RENEW_S` | `2` | heartbeat interval |
| `VIGIL_COMPENSATION_TIMEOUT_S` | `10` | how long the withdrawal of a staged review may take before it is recorded as `review_left_pending` |

### Sandbox (lower-only)

| Variable | Default | What it does |
|---|---|---|
| `VIGIL_SANDBOX` | `auto` | `auto` (Docker if usable), `docker`, or `process` |
| `VIGIL_DOCKER_IMAGE` | `vigil/sandbox-py:0.1` | built by `make sandbox-image` |
| `VIGIL_SANDBOX_MEMORY` | `768m` | container memory |
| `VIGIL_SANDBOX_MEMORY_SWAP` | `1g` | memory plus swap |
| `VIGIL_SANDBOX_CPUS` | `2` | CPUs |
| `VIGIL_SANDBOX_PIDS_LIMIT` | `256` | process count, against fork bombs |

The container always runs with no network, a read-only root, a non-root user and the tree mounted `:ro`.
None of those can be turned off by configuration.

### Gather (lower-only)

| Variable | Default | What it does |
|---|---|---|
| `VIGIL_GATHER_MAX_FILES` | `300` | folded into the size caps; the stricter value wins |
| `VIGIL_GATHER_MAX_CHANGED_LINES` | `20000` | the same, for lines |
| `VIGIL_GATHER_CONTEXT_TOKENS` | `24000` | the model's context budget; truncation is recorded as `context_truncated:N` |
| `VIGIL_GATHER_CI_JOB_KB` | `6` | CI log kept per job, in KiB |
| `VIGIL_GATHER_MAX_CI_JOBS` | `3` | CI jobs whose logs are read |
| `VIGIL_ESTIMATE_BYTES_PER_TOKEN` | `2.0` | conservative bytes-per-token used to size prompts before sending |

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `note: ~/.vigil/STOP is present`, and the run stops at once | the latch from `vigil kill --latch` | `uv run vigil clear-latch` |
| `RunAlreadyRecorded` | this head was already reviewed durably | expected; push a new commit, or drop `--durable` for a demo |
| `DailyBudgetExhausted` | today's durable spend reached `VIGIL_DAILY_BUDGET_USD` | wait for tomorrow (UTC) or raise the cap |
| `degraded{capability:"llm"}` | no key, cassette miss, or the provider is down | expected without a key; the analyzers still review |
| `the tests were NOT run` in the review | no usable sandbox | `make sandbox-image`, then `--sandbox --tree <checkout>` |
| webhook answers `401` to everything | no secret, or a different one on GitHub | set the same `GITHUB_WEBHOOK_SECRET` on both sides |
| `BROKEN` from `audit verify` | the trace was edited, truncated or appended to after the seal | the output names the first bad seq; treat the file as untrusted |
| `config <field>: <reason>` at startup | a malformed setting | the message names the field; the value is never printed |
| `StoreBusy` | another process holds the SQLite write lock beyond `VIGIL_DB_BUSY_MS` | one watcher per `VIGIL_HOME`, or raise the timeout |
| a run stays `running` after a crash | its lease has not expired yet | wait `VIGIL_LEASE_S`, then `uv run vigil resume --stale` |
