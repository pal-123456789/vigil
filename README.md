# Vigil

**An autonomous GitHub pull-request reviewer you can leave running unattended.**

Vigil reads a pull request, screens it for prompt injection, runs deterministic analyzers and
grounded model findings, executes the test suite on the base and head revisions inside a hardened
sandbox, proves any trivial fix green *before* pushing it, posts one atomic pending review — and
never merges. Every run leaves a hash-chained, Ed25519-sealed trace that replays byte-identically.

> **Status: under construction.** This repository is being built during the Agentware 2026
> hackathon (27–30 November 2026). Every number in this README is produced by a command in
> `scripts/` and checked by `make docs-check`; if a number is not yet measured it is not written here.

Track: **Developer Workflow** · Licence: **Apache-2.0**

See [AGENT.md](AGENT.md) for architecture, [SAFETY.md](SAFETY.md) for the guardrails that are
enforced in code, and [EVAL.md](EVAL.md) for measured results.
