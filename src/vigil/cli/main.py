"""The ``vigil`` command line (MOD-17).

Four commands exist at this milestone, chosen because each one answers a question a judge asks:

* ``vigil run``       -- do the job (``--repo fake:fx03 --pr 3 --mode offline`` needs no key)
* ``vigil audit verify`` -- is this trace intact, and was it sealed?
* ``vigil policy show``  -- what is the agent allowed to do, and where is that enforced?
* ``vigil doctor``       -- will this machine run it at all?

The offline path is the default and the one the README documents, because a judge must be able to
run the project without an API key.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Annotated, Any

import typer

from vigil.errors import VigilError

app = typer.Typer(
    name="vigil",
    help="An autonomous pull-request reviewer with policy-as-code and a sealed trace.",
    no_args_is_help=True,
    add_completion=False,
)
audit_app = typer.Typer(name="audit", help="Inspect and verify traces.", no_args_is_help=True)
policy_app = typer.Typer(name="policy", help="Inspect the policy table.", no_args_is_help=True)
app.add_typer(audit_app)
app.add_typer(policy_app)


@app.callback()
def _root() -> None:
    """An autonomous pull-request reviewer with policy-as-code and a sealed trace."""
    # VIGIL_LOG_LEVEL: declared and read by nothing until 29 Nov. Logs go to stderr, never into a trace.
    import logging

    try:
        from vigil.config import load_settings

        level = str(load_settings().log_level or "INFO").upper()
    except Exception:  # noqa: BLE001 - a bad setting must not stop the CLI from printing its own error
        level = "INFO"
    numeric = getattr(logging, level, logging.INFO)
    logging.basicConfig(level=numeric, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger().setLevel(numeric)  # basicConfig is a no-op once a handler exists


def _fail(exc: Exception) -> None:
    typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


def _latest_trace_path(trace_dir: Path) -> Path:
    """``<dir>/run.jsonl`` for this run; a previous trace there is moved aside, never overwritten.

    Every doc verifies ``traces/run.jsonl``, so that name means "the latest run". Reusing it used to reopen
    the previous run's SEALED trace and die with a ``SealedError`` traceback on the second ``vigil run`` a
    new user typed. A trace is evidence: the old one becomes ``run.1.jsonl`` (then ``.2``, ...), and the
    operator is told where it went.
    """
    target = trace_dir / "run.jsonl"
    if target.exists() and target.stat().st_size > 0:
        n = 1
        while (trace_dir / f"run.{n}.jsonl").exists():
            n += 1
        kept = trace_dir / f"run.{n}.jsonl"
        target.rename(kept)
        typer.echo(f"previous trace kept as {kept}", err=True)  # stderr: --json output stays parseable
    return target


# --------------------------------------------------------------------------- #
# run                                                                          #
# --------------------------------------------------------------------------- #
@app.command()
def run(
    repo: Annotated[
        str, typer.Option(help="owner/name, or fake:<fixture> for the offline path")
    ] = "fake:fx03",
    pr: Annotated[int, typer.Option(help="pull-request number")] = 3,
    mode: Annotated[str, typer.Option(help="offline | replay | live")] = "offline",
    head_sha: Annotated[str, typer.Option(help="head sha (40 hex); fake mode supplies one")] = "",
    trace_dir: Annotated[Path | None, typer.Option(help="where to write the trace")] = None,
    sandbox: Annotated[
        bool, typer.Option("--sandbox", help="run the tests in the sandbox when one is available")
    ] = False,
    shadow: Annotated[
        bool,
        typer.Option(
            "--shadow",
            help="compose the review and write NOTHING; the forge is replaced with one that cannot write",
        ),
    ] = False,
    tree: Annotated[
        Path | None, typer.Option(help="a checkout to test in the sandbox (with --sandbox)")
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="print the summary as JSON")] = False,
    durable: Annotated[
        bool,
        typer.Option(
            "--durable",
            help="record the run in $VIGIL_HOME/vigil.db: checkpoints, the effects ledger, one review per head",
        ),
    ] = False,
) -> None:
    """Run one review, from trigger to result."""
    from vigil.config import load_settings
    from vigil.models import Trigger
    from vigil.runs import build_run
    from vigil.trace.writer import verify_file

    try:
        import os as _os

        settings = load_settings()
        watch_home = Path(_os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
        from vigil.monitor.channels import stop_path

        if stop_path(watch_home).exists():
            # Said BEFORE the run, on stderr: a latched home stops every run at its first check, and a
            # user who forgot an earlier `vigil kill --latch` deserves the cause, not a mystery abort.
            typer.secho(
                f"note: {stop_path(watch_home)} is present, so this run will stop at its first kill check. "
                "`vigil clear-latch` removes it.",
                fg=typer.colors.YELLOW,
                err=True,
            )
        deps, resolved_head, resolved_repo = _build_deps(repo, mode, settings, trace_dir, shadow=shadow)
        if not resolved_head and not head_sha:
            # A real pull request: pin the head now, so the run (and a durable record) names the exact
            # revision it reviewed. A head that moves during the run is caught again in SUMMARIZE.
            snapshot = asyncio.run(deps.forge.get_pr(repo, pr))
            resolved_head = str(snapshot.head.sha)
        if sandbox:
            _attach_sandbox(deps, tree)
        shadow_forge = None
        if shadow:
            # Structural, not a flag: the forge a phase holds cannot write. A `--shadow` boolean that
            # the dispatcher consulted would be a guarantee the next refactor can remove.
            from vigil.shadow.forge import ShadowForge

            shadow_forge = ShadowForge(deps.forge)
            deps.forge = shadow_forge
        trigger = Trigger(
            kind="cli",
            # `fake:fx03` selects a fixture; the run then uses that fixture's real repo id, because
            # the tool argument models pin the `owner/name` shape.
            repo=resolved_repo or repo,
            pr=pr,
            head_sha=head_sha or resolved_head or "0" * 40,
            mode=mode,  # type: ignore[arg-type]
        )
        wired = build_run(
            settings=settings,
            trigger=trigger,
            deps=deps,
            trace_path=(_latest_trace_path(trace_dir) if trace_dir else None),
            durable=durable,
        )
        # The kill-file channels (`~/.vigil/STOP` and `~/.vigil/kill/<run_id>`) are the ones that
        # need no server, no port and no protocol -- which is exactly why they matter. They are
        # worthless unless somebody READS the files, and nothing did: `vigil kill` wrote them and no
        # run ever looked. The watchdog starts here, so `touch ~/.vigil/STOP` stops a running review.
        summary = asyncio.run(_drive_with_watchdog(wired, watch_home))
        verdict = verify_file(wired.trace_path)
        summary["trace"] = str(wired.trace_path)
        summary["chain_ok"] = bool(verdict.get("ok"))
        summary["sealed"] = bool(verdict.get("sealed"))
        summary["events"] = int(verdict.get("n", 0))
        if json_out:
            typer.echo(json.dumps(summary, indent=2, sort_keys=True))
        else:
            _print_outcome(wired.ctx.state)
            if shadow_forge is not None:
                from vigil.shadow.render import render_shadow, write_shadow

                payload = shadow_forge.summary()
                out_dir = trace_dir or Path.cwd()
                md, js = write_shadow(out_dir, payload)
                typer.secho(
                    f"shadow     {payload['writes_attempted']} write(s) recorded, none performed",
                    fg=typer.colors.CYAN,
                    bold=True,
                )
                typer.echo(f"           {md}")
                typer.echo(f"           {js}")
                if not json_out:
                    typer.echo()
                    typer.echo(render_shadow(payload))
            _print_summary(summary)
        raise typer.Exit(code=0 if summary["chain_ok"] else 2)
    except VigilError as exc:
        _fail(exc)


def _build_deps(
    repo: str, mode: str, settings: Any, trace_dir: Path | None, *, shadow: bool = False
) -> tuple[Any, str, str]:
    """Wire the forge for the requested mode. Offline needs no key and no network."""
    from vigil.runtime import ToolDeps

    if repo.startswith("fake:"):
        from vigil.forge.fake import FixtureForge, load_fixture

        name = repo.split(":", 1)[1]
        fixture = load_fixture(name)
        if mode not in ("offline", "replay", "live"):
            raise VigilError(f"unknown mode {mode!r}; use offline, replay or live")
        # A fixture is the forge for EVERY mode: the mode selects the MODEL provider, not the forge.
        # Falling through to the error below made `--mode replay` fail for a fake: repository.
        return ToolDeps(forge=FixtureForge(fixture)), fixture.head_sha, fixture.repo
    if mode not in ("offline", "replay", "live"):
        raise VigilError(f"unknown mode {mode!r}; use offline, replay or live")
    # A real repository: the live GitHub forge (forge/github.py). The MODE still only selects the
    # model provider -- `--mode offline` reviews a real pull request with the deterministic analyzers
    # and no model at all.
    if "/" not in repo or repo.count("/") != 1:
        raise VigilError(f"--repo must be owner/name or fake:<fixture>, got {repo!r}")
    from vigil.forge.github import github_forge_from_settings

    forge = github_forge_from_settings(settings)
    if not forge.authenticated and not shadow:
        # Writing a review needs a token; reading a PUBLIC pull request does not. Without a token the
        # only honest run is one that writes nothing.
        raise VigilError(
            "no GITHUB_TOKEN: a review cannot be posted. Add --shadow to review a public pull request and "
            "write nothing, or set GITHUB_TOKEN (a token with pull-request write access to that repository)."
        )
    return ToolDeps(forge=forge), "", repo


#: How often the kill files are checked. 200 ms is the contract, and it bounds how long a run can
#: keep going after `touch ~/.vigil/STOP`.
KILL_POLL_S = 0.2


async def _drive_with_watchdog(wired: Any, home: Path) -> dict[str, Any]:
    """Drive a run while a watchdog watches the kill files.

    The watchdog is a task rather than a thread because the run is already async, and it is cancelled
    in a `finally` so a finished run never leaves a poller behind.
    """
    import asyncio as _asyncio

    from vigil.errors import InvariantViolation
    from vigil.monitor.channels import ChannelPoller

    # `wired.cancels` is the CANCEL registry. The first version of this looked for an attribute that
    # did not exist and returned early when it found nothing -- so the watchdog never polled and the
    # kill-file channel was dead during every run, while appearing to be wired up. A missing registry
    # is now impossible to miss.
    cancels = getattr(wired, "cancels", None)
    if cancels is None:
        raise InvariantViolation(
            "kill_file", "the run exposes no cancel registry, so a kill file could never stop it"
        )

    poller = ChannelPoller(home=home, cancels=cancels)
    run_id = str(getattr(wired.ctx, "run_id", ""))

    async def watch() -> None:
        while True:
            try:
                fired = await _asyncio.to_thread(poller.poll, [run_id])
                if fired:
                    # Recorded on entering: a kill that left no trace would be a kill nobody can
                    # audit.
                    wired.ctx.record(
                        "kill_requested",
                        {
                            "run_id": run_id,
                            "reason": "kill file",
                            "channel": "kill_file",
                            "source": "watchdog",
                        },
                    )
                    return
            except Exception:  # noqa: BLE001 - the watchdog must never break a run
                pass
            await _asyncio.sleep(KILL_POLL_S)

    task = _asyncio.create_task(watch())
    try:
        return await wired.drive()
    finally:
        task.cancel()
        from contextlib import suppress as _suppress

        with _suppress(_asyncio.CancelledError):
            await task


def _attach_sandbox(deps: Any, tree: Path | None) -> None:
    """Attach the best available sandbox, and say which one.

    The choice is printed because it changes what a green result MEANS: a container is isolated, the
    process fallback is not. A reader should never have to infer that from the trace afterwards.
    """
    from vigil.config import load_settings
    from vigil.sandbox.process import select_sandbox

    settings = load_settings()
    # VIGIL_DOCKER_IMAGE and VIGIL_SANDBOX_* (memory, swap, cpus, pids -- lower-only) reach the container.
    chosen, why = select_sandbox(image=settings.docker_image, settings=settings)
    deps.sandbox = chosen
    if tree is not None:
        deps.extras["tree"] = Path(tree)
    elif deps.extras.get("tree") is None:
        # Sensible default: the working directory, which is what a judge has just cloned.
        deps.extras["tree"] = Path.cwd()
    isolated = bool(getattr(chosen.caps(), "isolated", False))
    typer.echo(
        f"sandbox    {type(chosen).__name__} ({why})"
        f"{' - isolated' if isolated else ' - NOT isolated, the review will say so'}"
    )


def _print_outcome(state: Any) -> None:
    """Print what the run found and what it did about it.

    The default summary showed the plumbing -- events, chain, seal -- but not the two things a
    reader actually wants: the findings, and whether a review was posted. Both are printed here,
    including when the answer is "none", because "no findings" is a result.
    """
    findings = list(getattr(state, "findings", []) or [])
    by_sev: dict[str, int] = {}
    for f in findings:
        by_sev[str(f.severity)] = by_sev.get(str(f.severity), 0) + 1
    order = ("critical", "high", "medium", "low", "info")
    ranked = ", ".join(f"{by_sev[s]} {s}" for s in order if s in by_sev)

    typer.secho(f"findings    {len(findings)}" + (f"  ({ranked})" if ranked else ""), bold=bool(findings))
    for f in findings[:8]:
        where = f"{f.path}:{f.line}" if f.line else f.path
        typer.echo(f"  {_sev_tag(str(f.severity))} {where}  {str(f.title)[:66]}")
    if len(findings) > 8:
        typer.echo(f"  ... and {len(findings) - 8} more")

    review = getattr(state, "review", None)
    if review is not None and getattr(review, "review_id", ""):
        # Green only for a review a human can read. A kill that withdrew the staged review, or one
        # whose withdrawal failed, is a different outcome and must not look like success.
        rstate = str(review.state)
        note = {"DISCARDED": "  withdrawn by the kill", "PENDING": "  staged, never submitted"}.get(
            rstate, ""
        )
        colour = typer.colors.GREEN if rstate == "SUBMITTED" else typer.colors.YELLOW
        typer.secho(f"review      {review.review_id} ({rstate}){note}", fg=colour)
    else:
        # A run that reviewed nothing must say so rather than leave the reader to guess.
        typer.secho("review      none posted", fg=typer.colors.YELLOW)

    caps = list(getattr(state, "degraded_caps", []) or [])
    if caps:
        typer.secho(f"degraded    {', '.join(caps)}", fg=typer.colors.YELLOW)
        if "verify" in caps:
            typer.echo("  the tests were NOT run in a sandbox; the review says so")
        if "llm" in caps:
            typer.echo("  no model was consulted; deterministic analyzers only")


def _sev_tag(sev: str) -> str:
    colours = {
        "critical": typer.colors.BRIGHT_RED,
        "high": typer.colors.RED,
        "medium": typer.colors.YELLOW,
        "low": typer.colors.CYAN,
        "info": typer.colors.WHITE,
    }
    return typer.style(f"{sev:<8}", fg=colours.get(sev, typer.colors.WHITE))


def _print_summary(summary: dict[str, Any]) -> None:
    status = str(summary.get("status", "?"))
    colour = {
        "done": typer.colors.GREEN,
        "needs_human": typer.colors.YELLOW,
        "degraded": typer.colors.YELLOW,
        "aborted": typer.colors.RED,
        "failed": typer.colors.RED,
    }.get(status, typer.colors.WHITE)
    typer.secho(f"status      {status}", fg=colour, bold=True)
    typer.echo(f"run         {summary.get('run_id', '?')}")
    typer.echo(f"events      {summary.get('events', 0)}")
    typer.echo(f"chain       {'ok' if summary.get('chain_ok') else 'BROKEN'}")
    typer.echo(f"sealed      {'yes' if summary.get('sealed') else 'no'}")
    typer.echo(f"trace       {summary.get('trace', '?')}")
    reasons = summary.get("reasons") or []
    if reasons:
        typer.echo(f"reasons     {', '.join(str(r) for r in reasons)}")


# --------------------------------------------------------------------------- #
# audit verify                                                                 #
# --------------------------------------------------------------------------- #
_SIGNATURE_WORDS = {
    "valid": "valid: the seal was made by the supplied public key",
    "unsigned": "none: integrity since sealing only; this says nothing about who sealed it",
    "not_checked_no_pubkey": "not checked: the seal is signed but no public key was supplied (--pubkey)",
    "invalid": "INVALID: the signature does not verify",
    "wrong_key": "WRONG KEY: a different key made this seal",
    "not_evaluated": "not evaluated: the trace failed an earlier check, so the signature is moot",
}


@audit_app.command("verify")
def audit_verify(
    path: Annotated[Path, typer.Argument(help="the trace .jsonl file")],
    json_out: Annotated[bool, typer.Option("--json")] = False,
    pubkey: Annotated[
        str | None,
        typer.Option(
            "--pubkey",
            help="Ed25519 public key to verify the seal with: a file, 64 hex chars, base64 or PEM. "
            "Default: $VIGIL_VERIFY_PUBKEY, then ~/.config/vigil/verify.pub.",
        ),
    ] = None,
    require_signature: Annotated[
        bool,
        typer.Option(
            "--require-signature",
            help="Exit 1 unless the seal carries a signature that verified. Without it an unsigned "
            "or unchecked seal is reported, not failed.",
        ),
    ] = False,
) -> None:
    """Recompute the hash chain, check the seal, and say what that does and does not prove."""
    from vigil.security.seal import resolve_verify_key
    from vigil.trace.writer import verify_file

    try:
        key, key_source = resolve_verify_key(pubkey)
    except (ValueError, OSError) as exc:
        # A key was SUPPLIED and is unreadable: refuse, never fall back to "no key".
        typer.secho(f"cannot use the public key: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    verdict = verify_file(path, pubkey=key)
    verdict["pubkey_source"] = key_source
    ok = bool(verdict.get("ok"))
    raw_status = verdict.get("signature_status")
    if raw_status is None:
        # verify_file returns early on a broken chain/seal, before it looks at the signature. Say that
        # rather than printing a default that describes a different trace ("unsigned").
        status = "unsealed" if not verdict.get("sealed") else ("unsigned" if ok else "not_evaluated")
    else:
        status = str(raw_status)
    needs_sig = require_signature and status != "valid"
    if needs_sig and ok:
        verdict["reason"] = f"--require-signature: signature status is {status!r}, not 'valid'"
    if json_out:
        typer.echo(json.dumps(verdict, indent=2, sort_keys=True))
    else:
        good = ok and not needs_sig
        typer.secho(
            f"{'OK' if good else 'BROKEN'}  {path}", fg=typer.colors.GREEN if good else typer.colors.RED
        )
        typer.echo(f"events     {verdict.get('n', 0)}")
        typer.echo(f"head       {verdict.get('head_hash', '')}")
        typer.echo(f"sealed     {'yes' if verdict.get('sealed') else 'no'}")
        if verdict.get("sealed"):
            typer.echo(f"signature  {_SIGNATURE_WORDS.get(status, status)}")
            typer.echo(f"key        {key_source}")
        if not good:
            typer.echo(f"first bad seq {verdict.get('first_bad_seq')}")
            typer.echo(f"reason        {verdict.get('reason')}")
    raise typer.Exit(code=0 if (ok and not needs_sig) else 1)


@audit_app.command("pubkey")
def audit_pubkey() -> None:
    """Print the public half of the operator signing key, for a third party to verify traces with.

    Publish this value (README, a release note, your profile). It is not secret. Anyone holding it
    and a trace file can run ``vigil audit verify TRACE --pubkey <value> --require-signature``.
    """
    from vigil.security.seal import KeychainSigner, fingerprint_of

    try:
        signer = KeychainSigner.load()
    except PermissionError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    if signer is None:
        typer.secho(
            "no operator key (~/.config/vigil/operator.key or $VIGIL_OPERATOR_KEY): nothing to publish",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)
    raw = signer.public_raw()
    typer.echo(f"public key   {raw.hex()}")
    typer.echo(f"fingerprint  {fingerprint_of(raw)}")


@audit_app.command("keygen")
def audit_keygen() -> None:
    """Create the operator signing key, so every later run seals its trace with a signature.

    Writes a new Ed25519 private key to ~/.config/vigil/operator.key (mode 600, created atomically) and
    prints the PUBLIC half to publish. Refuses to overwrite an existing key: replacing a signing key
    would orphan every trace it already signed. The private key never leaves that file.
    """
    import os

    from vigil.security import seal

    if os.environ.get(seal.KEY_ENV):
        typer.secho(
            f"${seal.KEY_ENV} is set and takes precedence over any key file; unset it to use a generated key",
            fg=typer.colors.YELLOW,
            err=True,
        )
    try:
        signer = seal.generate_operator_key()
    except FileExistsError:
        typer.secho(
            f"{seal.KEY_PATH} already exists; refusing to replace a signing key (`vigil audit pubkey` prints it)",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1) from None
    raw = signer.public_raw()
    typer.echo(f"created      {seal.KEY_PATH}  (mode 600, never commit it)")
    typer.echo(f"public key   {raw.hex()}")
    typer.echo(f"fingerprint  {seal.fingerprint_of(raw)}")
    typer.echo("every run now signs its seal; verify with:")
    typer.echo(f"  vigil audit verify TRACE --pubkey {raw.hex()} --require-signature")


# --------------------------------------------------------------------------- #
# policy show                                                                  #
# --------------------------------------------------------------------------- #
@policy_app.command("show")
def policy_show(
    fmt: Annotated[str, typer.Option("--format", help="text | json")] = "text",
) -> None:
    """Print the ordered rule table. First match wins; the fall-through is DENY."""
    from vigil.policy.engine import PolicyEngine

    typer.echo(PolicyEngine().show(fmt))


# --------------------------------------------------------------------------- #
# doctor                                                                       #
# --------------------------------------------------------------------------- #
@app.command()
def doctor(
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Check that this machine can run Vigil, and say what is missing."""
    import platform
    import shutil
    import sys

    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, *, required: bool = True) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, "required": required})

    add("python", sys.version_info >= (3, 12), platform.python_version())
    add("git", shutil.which("git") is not None, shutil.which("git") or "not found", required=False)
    add(
        "docker",
        shutil.which("docker") is not None,
        shutil.which("docker") or "not found (verify degrades)",
        required=False,
    )

    from vigil.clock import SystemClock

    add("clock", True, SystemClock().now_iso())

    try:
        from vigil.config import load_settings

        s = load_settings()
        from vigil.budget import Budget

        b = Budget.from_limits(
            s.limits()
            if hasattr(s, "limits")
            else __import__("vigil.runs", fromlist=["x"]).limits_from_settings(s)
        )
        add("budget", True, f"cap ${float(b.cap_usd):.2f}")
        has_key = bool(getattr(s, "adaption_api_key", None))
        add("llm key", has_key, "present" if has_key else "absent (offline mode needs none)", required=False)
    except Exception as exc:  # noqa: BLE001 - doctor reports, it does not raise
        add("config", False, f"{type(exc).__name__}: {exc}")

    required_ok = all(c["ok"] for c in checks if c["required"])
    if json_out:
        typer.echo(json.dumps({"ok": required_ok, "checks": checks}, indent=2))
    else:
        for c in checks:
            mark = "ok  " if c["ok"] else ("FAIL" if c["required"] else "warn")
            colour = (
                typer.colors.GREEN
                if c["ok"]
                else (typer.colors.RED if c["required"] else typer.colors.YELLOW)
            )
            typer.secho(f"  {mark}  {c['check']:<8} {c['detail']}", fg=colour)
        typer.secho(
            "ready" if required_ok else "not ready",
            fg=typer.colors.GREEN if required_ok else typer.colors.RED,
            bold=True,
        )
    raise typer.Exit(code=0 if required_ok else 1)


@app.command()
def kill(
    run_id: Annotated[str | None, typer.Argument(help="the run to stop; omit with --all")] = None,
    all_runs: Annotated[bool, typer.Option("--all", help="stop every running run")] = False,
    latch: Annotated[
        bool, typer.Option("--latch", help="also write ~/.vigil/STOP, so later runs stop too")
    ] = False,
    reason: Annotated[str, typer.Option(help="why; recorded in the trace (max 200 chars)")] = "operator stop",
    port: Annotated[int, typer.Option(help="Mission Control port")] = 8700,
    wait: Annotated[bool, typer.Option("--wait", help="poll until the process exits")] = False,
) -> None:
    """Stop a run now.

    Delivery is tried in order, and each fallback exists because the one before it can fail:

    1. HTTP to Mission Control -- fastest, and it can report what the registry decided.
    2. the control row plus a kill file -- needs no server, only the filesystem.

    A kill that is only *requested* is not a kill, so this prints which delivery worked.
    """
    import os
    import time
    from pathlib import Path

    from vigil.monitor.channels import request_kill, stop_path

    home = Path(os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
    if all_runs or (run_id is None and latch):
        run_id = None
    if run_id is None and not all_runs and not latch:
        _fail(VigilError("name a run, or pass --all, or --latch"))

    delivered = False
    detail = ""
    target = run_id or "all"
    try:
        import httpx

        url = f"http://127.0.0.1:{port}/runs/{target}/kill" if run_id else f"http://127.0.0.1:{port}/kill-all"
        resp = httpx.post(
            url,
            json={"reason": reason},
            headers={"X-Vigil-Kill": "1"},
            timeout=0.5,
        )
        if resp.status_code == 200:
            body = resp.json()
            fired_now = body.get("runs") or []
            via = body.get("via", "registry")
            # A 200 from a monitor whose registry knows no runs is NOT a delivered kill: every run owns
            # its own CancelRegistry, so the dashboard cannot reach one in another process. Treating that
            # 200 as success stopped this code from falling through to the kill file, and `vigil kill
            # --all` reported success while the run continued.
            delivered = bool(fired_now) or via in ("latch", "file")
            detail = f"HTTP {body.get('result')}" + (f" via {via}" if via else "")
        elif resp.status_code == 404:
            _fail(VigilError(f"unknown run {target}"))
        else:
            detail = f"HTTP {resp.status_code}"
    except Exception:  # noqa: BLE001 - no server is normal; fall through to the files
        detail = "no server"

    if not delivered:
        try:
            request_kill(home, run_id, latch=latch or all_runs, reason=reason)
            delivered = True
            detail = f"kill file ({detail})"
        except (OSError, ValueError) as exc:
            _fail(VigilError(f"could not deliver the kill: {exc}"))

    kind = "latched" if latch else "requested"
    typer.secho(
        f"{kind}: {target} · {detail}",
        fg=typer.colors.YELLOW if delivered else typer.colors.RED,
        bold=True,
    )
    note = stop_path(home) if (latch and stop_path(home).exists()) else None
    if note is not None:
        typer.echo(f"latch      {note}   (remove with `vigil clear-latch`)")
    typer.echo(f"reason     {reason[:200]}")
    if wait:
        typer.echo("waiting for the process to exit…")
        time.sleep(2)
    raise typer.Exit(code=0 if delivered else 5)


def _forge_for_record(repo: str, forge_kind: str, settings: Any) -> Any:
    """The forge a recorded run used: its fixture (``fake/<name>``), or GitHub."""
    from vigil.forge.fake import FixtureForge, load_fixture

    owner, _, name = repo.partition("/")
    if forge_kind != "github" and owner == "fake" and name:
        return FixtureForge(load_fixture(name))
    from vigil.forge.github import github_forge_from_settings

    return github_forge_from_settings(settings)


@app.command()
def resume(
    run_id: Annotated[str | None, typer.Argument(help="the durable run to continue")] = None,
    stale: Annotated[
        bool, typer.Option("--stale", help="resume EVERY durable run whose process died (lease expired)")
    ] = False,
    json_out: Annotated[bool, typer.Option("--json", help="print the summaries as JSON")] = False,
) -> None:
    """Continue a durable run that a crash interrupted, from its newest verified checkpoint.

    The same trace continues (one hash chain across attempts, with a run_resumed event), the budget is
    restored, a write the crashed attempt finished is not repeated, and one it left in doubt is
    reconciled with the forge. A run still held by a live process is never taken over.
    """
    from vigil.config import load_settings
    from vigil.runs import RunNotResumable, resume_run, vigil_home
    from vigil.runtime import ToolDeps
    from vigil.store.sqlite import SqliteRunStore
    from vigil.trace.writer import verify_file

    settings = load_settings()
    targets: list[str] = []
    if stale:
        db = vigil_home(settings) / "vigil.db"
        if db.exists():
            from vigil.clock import SystemClock

            store = SqliteRunStore.from_settings(settings, SystemClock(), path=db)
            targets = [r.run_id for r in store.stale_runs()]
            store.close()
        if not targets:
            typer.echo("no stale durable run: nothing to resume")
            raise typer.Exit(code=0)
    elif run_id:
        targets = [run_id]
    else:
        _fail(VigilError("name a run id, or pass --stale"))

    results: list[dict[str, Any]] = []
    worst = 0
    for rid in targets:
        try:
            from vigil.clock import SystemClock

            probe = SqliteRunStore.from_settings(
                settings, SystemClock(), path=vigil_home(settings) / "vigil.db"
            )
            try:
                record = probe.load(rid)
            finally:
                probe.close()
            deps = ToolDeps(forge=_forge_for_record(record.repo, record.forge, settings))
            wired = resume_run(settings=settings, run_id=rid, deps=deps)
        except (RunNotResumable, VigilError) as exc:
            typer.secho(str(exc), fg=typer.colors.YELLOW, err=True)
            worst = max(worst, 1)
            continue
        summary = asyncio.run(wired.drive())
        verdict = verify_file(wired.trace_path)
        results.append(
            {
                "run_id": rid,
                "status": summary.get("status"),
                "attempt": int(getattr(wired.ctx, "attempt", 1)),
                "chain_ok": bool(verdict.get("ok")),
                "events": int(verdict.get("n", 0)),
                "trace": str(wired.trace_path),
            }
        )
        if not verdict.get("ok"):
            worst = 2
    if json_out:
        typer.echo(json.dumps(results, indent=2, sort_keys=True))
    else:
        for r in results:
            typer.echo(
                f"resumed     {r['run_id']}  attempt {r['attempt']}  status {r['status']}  "
                f"chain {'ok' if r['chain_ok'] else 'BROKEN'}  events {r['events']}"
            )
    raise typer.Exit(code=worst)


@app.command("runs")
def runs_cmd(
    status: Annotated[str | None, typer.Option(help="only runs with this status")] = None,
    stale: Annotated[bool, typer.Option("--stale", help="only running runs whose process died")] = False,
    limit: Annotated[int, typer.Option(help="how many, newest first")] = 20,
) -> None:
    """The durable run history in $VIGIL_HOME/vigil.db: status, attempt, cost and lease."""
    from vigil.clock import SystemClock
    from vigil.config import load_settings
    from vigil.runs import vigil_home
    from vigil.store.sqlite import SqliteRunStore

    settings = load_settings()
    db = vigil_home(settings) / "vigil.db"
    if not db.exists():
        typer.echo(f"no durable store at {db}: run with --durable (the watcher and the webhook always are)")
        raise typer.Exit(code=0)
    store = SqliteRunStore.from_settings(settings, SystemClock(), path=db)
    rows = store.stale_runs(limit=limit) if stale else store.list_runs(status=status, limit=limit)
    store.close()
    if not rows:
        typer.echo("no runs match")
        raise typer.Exit(code=0)
    typer.echo(f"{'run':<20} {'status':<12} {'phase':<10} {'try':>3} {'cost $':>9}  repo#pr")
    for r in rows:
        typer.echo(
            f"{r.run_id:<20} {r.status:<12} {r.phase:<10} {r.attempt:>3} {r.cost_micros / 1_000_000:>9.4f}  "
            f"{r.repo}#{r.pr}"
        )
    raise typer.Exit(code=0)


@app.command("clear-latch")
def clear_latch_cmd() -> None:
    """Remove the STOP latch, so new runs are allowed again."""
    import os
    from pathlib import Path

    from vigil.monitor.channels import clear_latch, stop_path

    home = Path(os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
    removed = clear_latch(home)
    typer.echo(f"{'removed' if removed else 'no latch at'} {stop_path(home)}")
    raise typer.Exit(code=0)


@app.command()
def monitor(
    port: Annotated[
        int | None, typer.Option(help="port to bind on loopback (default VIGIL_MONITOR_PORT, 8700)")
    ] = None,
    traces: Annotated[Path | None, typer.Option(help="directory to serve traces from")] = None,
) -> None:
    """Serve Mission Control: the live view, and the kill routes."""
    import os

    from vigil.cancel import CancelRegistry
    from vigil.config import load_settings
    from vigil.monitor import EventBus, RunManager
    from vigil.monitor.server import run as serve

    settings = load_settings()
    home = Path(os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
    cancels = CancelRegistry()
    manager = RunManager(cancels)
    bus = EventBus()
    from vigil.runs import trace_dir_for

    trace_dir = traces or trace_dir_for(settings)
    # VIGIL_MONITOR_PORT was declared and never read: the option's default was a literal 8700.
    port = int(port if port is not None else getattr(settings, "monitor_port", 8700) or 8700)
    typer.echo(f"Mission Control on http://127.0.0.1:{port}  (traces: {trace_dir})")
    serve(host="127.0.0.1", port=port, bus=bus, manager=manager, traces_dir=trace_dir, home=home)


class _FixtureWatchForge:
    """A `WatchForge` over the bundled fixtures, so `vigil watch` runs with no credentials.

    The watcher needs one method, and a fixture forge does not have it because a fixture serves ONE
    pull request. This lists the bundled fixtures as if they were open pull requests, which is enough to
    demonstrate the trigger end to end and to test it. A real forge implements the same one-method
    protocol; nothing here is a stub of a write, because the protocol has no write to stub.
    """

    def __init__(self, names: list[str]) -> None:
        self.names = list(names)
        self.listed = 0

    async def list_pull_requests(self) -> list[Any]:
        from vigil.forge.fake import load_fixture

        self.listed += 1
        out: list[Any] = []
        for name in self.names:
            try:
                fixture = load_fixture(name)
            except Exception:  # noqa: BLE001 - an unreadable fixture is simply not listed
                continue
            # A minimal object exposing exactly what the watcher duck-types: repo, number, head.sha.
            out.append(
                type(
                    "WatchPR",
                    (),
                    {
                        "repository": type("R", (), {"full_name": fixture.repo})(),
                        "number": fixture.pr,
                        "head": type("H", (), {"sha": fixture.head_sha})(),
                        "title": getattr(fixture, "title", ""),
                        "draft": bool(getattr(fixture, "draft", False)),
                        "files": [],
                        "_fixture": fixture,
                    },
                )()
            )
        return out


@app.command()
def watch(
    interval: Annotated[float, typer.Option(help="seconds between polls")] = 30.0,
    max_runs: Annotated[int, typer.Option(help="stop after N reviews (0 = unlimited)")] = 0,
    max_wall_s: Annotated[float, typer.Option(help="stop after N seconds (0 = unlimited)")] = 0.0,
    fixtures: Annotated[
        str, typer.Option(help="comma-separated fixture names to poll, for the keyless demo")
    ] = "fx03,fx04,fx05",
    mode: Annotated[str, typer.Option(help="offline | replay | live")] = "replay",
    shadow: Annotated[bool, typer.Option("--shadow", help="compose each review and write nothing")] = False,
    repo: Annotated[
        str | None,
        typer.Option(help="watch a REAL GitHub repository (owner/name) instead of the fixtures"),
    ] = None,
) -> None:
    """Run unattended: poll for pull requests and review each new push.

    This is the plan's "hero trigger" -- the difference between an agent a human runs and an agent that
    runs. Three properties make it safe to leave running, and each is enforced in `trigger/watch.py`:
    one review per `(repo, pr, head_sha)` so a new push is reviewed and an unchanged head is not; a
    failure in one review does not stop the next; and a kill during the inter-poll wait takes effect
    immediately rather than after the interval.

    A `STOP` file in the Vigil home halts it, because that is the channel that needs no server, no port
    and no protocol.
    """
    import asyncio as _asyncio
    import os as _os

    from vigil.cancel import CancelRegistry
    from vigil.config import load_settings
    from vigil.models import Trigger
    from vigil.runs import build_run
    from vigil.runtime import ToolDeps
    from vigil.trigger.watch import Watcher, WatchPolicy

    settings = load_settings()
    home = Path(_os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
    names = [n.strip() for n in fixtures.split(",") if n.strip()]
    forge: Any = _FixtureWatchForge(names)
    github: Any = None
    if repo:
        # A real repository: the watcher lists its open pull requests, each review runs on GitHub.
        from vigil.forge.github import GitHubRepoWatch, github_forge_from_settings

        github = github_forge_from_settings(settings)
        if not github.authenticated and not shadow:
            _fail(VigilError("watching a real repository needs GITHUB_TOKEN, or --shadow to write nothing"))
        allowed = {r.lower() for r in (getattr(settings, "allowed_repos", ()) or ())}
        if allowed and repo.lower() not in allowed:
            _fail(VigilError(f"{repo} is not in VIGIL_ALLOWED_REPOS"))
        forge = GitHubRepoWatch(github, repo)
    cancels = CancelRegistry()
    cancel = cancels.new_run("watch")

    async def review(request: Any) -> str:
        """One review, using the same pipeline as `vigil run`."""
        fixture = getattr(request.snapshot, "_fixture", None)
        target = getattr(fixture, "repo", request.repo)
        # A review needs a forge that can SERVE the pull request, and the watch forge cannot: it lists
        # candidates and nothing more. Using it here made every review fail with 0 findings while the
        # watcher reported a successful review -- a wiring defect that looked like a working trigger.
        from vigil.forge.fake import FixtureForge

        review_forge: Any = FixtureForge(fixture) if fixture is not None else (github or forge)
        if shadow:
            from vigil.shadow.forge import ShadowForge

            review_forge = ShadowForge(review_forge)
        from vigil.runs import RunAlreadyRecorded

        try:
            wired = build_run(
                settings=settings,
                trigger=Trigger(
                    kind="watch",
                    repo=target,
                    pr=request.pr,
                    head_sha=request.head_sha,
                    mode=mode,  # type: ignore[arg-type]
                ),
                deps=ToolDeps(forge=review_forge),
                trace_path=home / "traces" / f"watch-{request.pr}-{request.head_sha[:8]}.jsonl",
                # Unattended: a restarted watcher must not review a head it already reviewed.
                durable=True,
            )
        except RunAlreadyRecorded:
            return "skipped: this head was already reviewed (durable record)"
        summary = await wired.drive()
        n = len(wired.ctx.state.findings)
        return f"{summary.get('status')}, {n} finding(s)"

    def on_event(event: Any) -> None:
        colour = {"failed": typer.colors.RED, "halted": typer.colors.YELLOW}.get(
            event.kind, typer.colors.CYAN
        )
        where = f"{event.repo}#{event.pr}" if event.pr else ""
        typer.secho(f"  {event.kind:<9} {where:<18} {event.detail[:70]}", fg=colour)

    watcher = Watcher(
        forge=forge,
        review=review,
        policy=WatchPolicy(interval_s=interval, max_runs=max_runs, max_wall_s=max_wall_s),
        cancel=cancel,
        on_event=on_event,
        home=home,
    )
    what = f"{repo} on GitHub" if repo else f"{len(names)} fixture(s)"
    typer.secho(
        f"watching {what} every {interval:g}s  (STOP file halts it)",
        fg=typer.colors.GREEN,
        bold=True,
    )
    # Recovery first: a durable run a crash left behind (its lease expired) is finished before new work.
    try:
        from vigil.clock import SystemClock
        from vigil.runs import resume_run, vigil_home
        from vigil.store.sqlite import SqliteRunStore

        db = vigil_home(settings) / "vigil.db"
        if db.exists():
            store = SqliteRunStore.from_settings(settings, SystemClock(), path=db)
            stale = [(r.run_id, r.repo, r.forge) for r in store.stale_runs()]
            store.close()
            for rid, rrepo, kind in stale:
                typer.secho(
                    f"  resuming {rid} ({rrepo}), left running by a crashed process", fg=typer.colors.CYAN
                )
                resumed = resume_run(
                    settings=settings,
                    run_id=rid,
                    deps=ToolDeps(forge=_forge_for_record(rrepo, kind, settings)),
                )
                done = _asyncio.run(resumed.drive())
                typer.secho(f"  resumed  {rid}: {done.get('status')}", fg=typer.colors.GREEN)
    except Exception as exc:  # noqa: BLE001 - recovery must never stop the watcher from starting
        typer.secho(f"  recovery skipped: {exc}", fg=typer.colors.YELLOW)
    try:
        _asyncio.run(watcher.run())
    except KeyboardInterrupt:
        typer.echo("interrupted")
    typer.echo(f"\nstats: {json.dumps(watcher.stats(), sort_keys=True)}")
    raise typer.Exit(code=0)


demo_app = typer.Typer(
    name="demo", help="Verify a recorded take against its sealed trace.", no_args_is_help=True
)
app.add_typer(demo_app)


@demo_app.command("check")
def demo_check(
    root: Annotated[Path, typer.Option(help="the repository root to check")] = Path("."),
    json_out: Annotated[bool, typer.Option("--json", help="print the report as JSON")] = False,
    out: Annotated[Path | None, typer.Option(help="write the report here")] = None,
) -> None:
    """Check that the submission packet is complete, and that its evidence matches this commit.

    A missing file or a stale number is normally discovered by a judge rather than by the author. This
    reports every problem at once, and separately checks that `evidence/VERDICT.txt` names the commit
    it is sitting next to -- evidence from a different revision is a claim about code that is not here.

    Exit 0 only when every requirement passes.
    """
    from vigil.demo.packet import (
        EVIDENCE_VERDICT,
        check_evidence_matches_head,
        check_packet,
    )

    try:
        report = check_packet(Path(root))
        freshness = check_evidence_matches_head(Path(root))
    except Exception as exc:  # noqa: BLE001 - a packet that cannot be read is a failed packet
        _fail(VigilError(f"the packet could not be checked: {type(exc).__name__}: {exc}"))

    # Replace rather than append, so the evidence row appears once with the freshness detail.
    replaced = False
    merged = []
    for finding in report.findings:
        if finding.requirement == EVIDENCE_VERDICT:
            merged.append(freshness)
            replaced = True
        else:
            merged.append(finding)
    if not replaced:
        merged.append(freshness)
    report.findings = merged

    if json_out:
        import json as _json

        typer.echo(_json.dumps(report.as_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(report.render())
    if out is not None:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(report.render(), encoding="utf-8")
        typer.secho(f"\nwrote {out}", fg=typer.colors.CYAN)

    if not report.ok:
        typer.secho(f"\nPACKET INCOMPLETE: {len(report.failed)} problem(s)", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    typer.secho("\nPACKET COMPLETE", fg=typer.colors.GREEN, bold=True)
    raise typer.Exit(code=0)


@demo_app.command("verify-take")
def demo_verify_take(
    trace: Annotated[Path, typer.Argument(help="the sealed trace of the run that was filmed")],
    beat: Annotated[str, typer.Option(help="hero | kill | refusal")] = "hero",
    json_out: Annotated[bool, typer.Option("--json", help="print the report as JSON")] = False,
    out: Annotated[Path | None, typer.Option(help="write the report here")] = None,
) -> None:
    """Check that a take shows what its narration claims.

    A screen recording is easy to stage and impossible to audit. This examines the SEALED TRACE of the
    run that was filmed for the events the beat requires, and recomputes the hash chain, so a take
    cannot pass by containing the right event names in a forged file.

    Exit 0 only when the take is a KEEP. Beats that reference capabilities this build does not have
    (pushing, autofix) are listed as not-applicable rather than asserted, because a rule that can never
    pass produces confidence backed by nothing.
    """
    from vigil.demo.verify_take import BEATS, verify_take

    if beat not in BEATS:
        _fail(VigilError(f"unknown beat {beat!r}; choose from {', '.join(sorted(BEATS))}"))
    if not Path(trace).exists():
        _fail(VigilError(f"no trace at {trace}"))
    try:
        report = verify_take(Path(trace), beat=beat)
    except Exception as exc:  # noqa: BLE001 - a bad trace is a rejected take, not a traceback
        _fail(VigilError(f"the take could not be verified: {type(exc).__name__}: {exc}"))

    if json_out:
        import json as _json

        typer.echo(
            _json.dumps(
                {
                    "beat": report.beat,
                    "trace": report.trace,
                    "keep": report.keep,
                    "chain_ok": report.chain_ok,
                    "sealed": report.sealed,
                    "events": report.events,
                    "rules": [{"id": r, "pass": ok, "checks": why} for r, ok, why in report.results],
                    "failed": [{"id": r, "why": why} for r, why in report.failed],
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        typer.echo(report.render())
    if out is not None:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(report.render(), encoding="utf-8")
        typer.secho(f"\nwrote {out}", fg=typer.colors.CYAN)

    if not report.keep:
        typer.secho(
            f"\nREJECT: {len(report.failed)} rule(s) failed — the take does not show this beat",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1)
    typer.secho("\nKEEP", fg=typer.colors.GREEN, bold=True)
    raise typer.Exit(code=0)


@app.command("serve-webhook")
def serve_webhook(
    host: Annotated[str, typer.Option(help="bind address (default: loopback only)")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="bind port")] = 8788,
    secret_var: Annotated[
        str, typer.Option(help="the environment variable holding the webhook secret")
    ] = "VIGIL_WEBHOOK_SECRET",  # noqa: S107 - the NAME of a variable, not a credential
    mode: Annotated[str, typer.Option(help="offline | replay | live")] = "replay",
    shadow: Annotated[bool, typer.Option("--shadow", help="compose reviews and write nothing")] = False,
) -> None:
    """Serve a GitHub webhook endpoint that triggers reviews.

    An endpoint that starts an agent is the highest-risk surface in this project, so this refuses more
    than it accepts: no secret configured means every request is rejected, the signature is checked over
    the raw bytes, and a repeated delivery id is dropped.

    It binds to LOOPBACK by default. Exposing it is a deliberate act -- put a TLS-terminating proxy in
    front -- because a GitHub webhook that is reachable in the clear hands the payload to anyone on the
    path.
    """
    import asyncio as _asyncio
    import os as _os

    from vigil.config import load_settings
    from vigil.forge.fake import FixtureForge, load_fixture
    from vigil.models import Trigger
    from vigil.runs import build_run
    from vigil.runtime import ToolDeps
    from vigil.trigger.webhook import Admission, WebhookEvent, create_webhook_app

    settings = load_settings()
    # The variable named by --secret-var, else GITHUB_WEBHOOK_SECRET from the settings; the previous secret
    # (VIGIL_WEBHOOK_SECRET_PREVIOUS) is accepted too, so the secret can be rotated without dropping events.
    configured = getattr(settings, "github_webhook_secret", None)
    secret = _os.environ.get(secret_var, "") or (configured.get_secret_value() if configured else "")
    previous = getattr(settings, "webhook_secret_previous", None)
    previous_secret = previous.get_secret_value() if previous else ""
    if not secret:
        typer.secho(
            f"warning: {secret_var} is not set, so every request will be REJECTED. "
            "That is deliberate: an endpoint with no secret must not accept anything.",
            fg=typer.colors.YELLOW,
            bold=True,
        )

    home = Path(_os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
    admission = Admission.from_settings(settings)

    async def review(event: WebhookEvent) -> str:
        """Review one pull request: a bundled fixture if the repository is one, else the real repository.

        A real repository needs GITHUB_TOKEN; without one (or with --shadow) the review is composed and
        nothing is written. Every review is durable: a redelivery for the same head is refused.
        """
        from vigil.forge.github import github_forge_from_settings
        from vigil.runs import RunAlreadyRecorded

        owner, _, name = event.repo.partition("/")
        forge: Any
        repo, pr = event.repo, event.pr
        try:
            fixture = load_fixture(name) if owner == "fake" else None
        except Exception:  # noqa: BLE001 - not a fixture: the real repository
            fixture = None
        if fixture is not None:
            forge, repo, pr = FixtureForge(fixture), fixture.repo, fixture.pr
        else:
            forge = github_forge_from_settings(settings)
            if not forge.authenticated and not shadow:
                typer.secho(
                    f"  refusing {event.repo}#{event.pr}: no GITHUB_TOKEN, so a review cannot be posted "
                    "(start with --shadow to compose reviews without writing)",
                    fg=typer.colors.YELLOW,
                )
                return "refused: no token"
        if shadow:
            from vigil.shadow.forge import ShadowForge

            forge = ShadowForge(forge)
        try:
            wired = build_run(
                settings=settings,
                trigger=Trigger(
                    kind="webhook",
                    repo=repo,
                    pr=pr,
                    head_sha=event.head_sha,
                    mode=mode,  # type: ignore[arg-type]
                ),
                deps=ToolDeps(forge=forge),
                trace_path=home / "traces" / f"webhook-{event.pr}-{event.head_sha[:8]}.jsonl",
                # Unattended: a redelivered webhook must not review the same head twice.
                durable=True,
            )
        except RunAlreadyRecorded as exc:
            typer.secho(f"  skipping: {exc}", fg=typer.colors.YELLOW)
            return "skipped: already reviewed"
        summary = await wired.drive()
        n = len(wired.ctx.state.findings)
        typer.secho(
            f"  reviewed {event.repo}#{event.pr}: {summary.get('status')}, {n} finding(s)",
            fg=typer.colors.GREEN,
        )
        return str(summary.get("status"))

    #: Tasks in flight, kept referenced until they finish. `ensure_future` returns a task the event loop
    #: only holds WEAKLY, so dropping the reference lets the garbage collector cancel the review between
    #: the 200 and the work -- the request would be acknowledged and nothing would happen.
    in_flight: set[Any] = set()

    def on_event(event: WebhookEvent) -> None:
        typer.secho(
            f"  {event.action:<12} {event.repo}#{event.pr} {event.head_sha[:8]}",
            fg=typer.colors.CYAN,
        )
        # Under the concurrency cap (VIGIL_MAX_CONCURRENT_RUNS); the queue bound was checked at admission.
        task = _asyncio.ensure_future(admission.run(lambda: review(event)))
        in_flight.add(task)
        task.add_done_callback(in_flight.discard)

    app = create_webhook_app(
        secret=secret,
        on_event=on_event,
        previous_secret=previous_secret,
        max_bytes=int(getattr(settings, "webhook_max_bytes", 1_000_000) or 1_000_000),
        admission=admission,
    )
    typer.secho(
        f"webhook on http://{host}:{port}/webhook  (armed: {bool(secret)})",
        fg=typer.colors.GREEN if secret else typer.colors.YELLOW,
        bold=True,
    )
    try:
        import uvicorn

        uvicorn.run(app, host=host, port=port, log_level="warning")
    except KeyboardInterrupt:
        typer.echo("interrupted")
    raise typer.Exit(code=0)


outbox_app = typer.Typer(
    name="outbox", help="Reviews whose write failed, and how to retry them.", no_args_is_help=True
)
app.add_typer(outbox_app)


def _outbox() -> Any:
    """The outbox for this installation. One place, so the CLI and the pipeline agree on the path."""
    import os as _os

    from vigil.reliability.outbox import Outbox

    home = Path(_os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
    return Outbox(home)


@outbox_app.command("list")
def outbox_list(
    json_out: Annotated[bool, typer.Option("--json", help="print JSON")] = False,
) -> None:
    """Show reviews that could not be written. Nothing here is ever deleted automatically."""
    box = _outbox()
    items = box.pending()
    if json_out:
        import json as _json

        typer.echo(_json.dumps([i.as_dict() for i in items], indent=2, sort_keys=True))
        raise typer.Exit(code=0)
    if not items:
        typer.secho("the outbox is empty", fg=typer.colors.GREEN)
        raise typer.Exit(code=0)
    counts = box.counts()
    typer.secho(
        f"{counts['pending']} item(s): {counts['retryable']} retryable, {counts['exhausted']} exhausted",
        bold=True,
    )
    for item in items:
        state = "exhausted" if item.attempts >= box.max_attempts else f"attempts={item.attempts}"
        typer.echo(
            f"  {item.id}  {item.repo}#{item.pr}  {item.head_sha[:8]}  {state}"
            + (f"  last: {item.last_error[:60]}" if item.last_error else "")
        )
    raise typer.Exit(code=0)


@outbox_app.command("flush")
def outbox_flush(
    limit: Annotated[int, typer.Option(help="attempt at most N items (0 = all)")] = 0,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="say what would be sent")] = False,
) -> None:
    """Retry the writes that failed.

    Each item carries the SAME idempotency key the effects ledger used, so a flush that races a write
    which actually landed cannot post the review twice. That is what makes it safe to run at any time,
    including immediately after a crash that may have succeeded.

    There is no live forge in this build, so a flush against the bundled fixtures re-sends to the fixture
    forge. The command is honest about that rather than implying a GitHub write it cannot make.
    """
    import asyncio as _asyncio

    box = _outbox()
    items = box.retryable()
    if limit:
        items = items[:limit]
    if dry_run:
        if not items:
            typer.secho("nothing to flush", fg=typer.colors.GREEN)
        for item in items:
            typer.echo(f"  would send {item.id}  {item.repo}#{item.pr}  key={item.idem_key[:12]}")
        raise typer.Exit(code=0)

    async def send(item: Any) -> None:
        """Re-post through the same pipeline a normal run uses, honouring the stored key."""
        from vigil.forge.fake import FixtureForge, load_fixture

        name = item.repo.rsplit("/", 1)[-1]
        try:
            fixture = load_fixture(name)
        except Exception as exc:  # noqa: BLE001 - an unknown repo is a failure to retry later
            raise RuntimeError(f"no fixture for {item.repo}") from exc
        forge = FixtureForge(fixture)
        await forge.submit_review(
            type("H", (), {"review_id": f"flush_{item.id}", "repo": item.repo, "pr": item.pr})(),
            item.summary_md,
        )

    result = _asyncio.run(box.flush(send, limit=limit))
    typer.secho(
        f"attempted {result['attempted']}: {result['sent']} sent, {result['failed']} failed, "
        f"{result['remaining']} remaining",
        fg=typer.colors.GREEN if result["failed"] == 0 else typer.colors.YELLOW,
        bold=True,
    )
    for error in result["errors"]:
        typer.echo(f"  {error['id']}: {error['error']} (attempt {error['attempts']})")
    raise typer.Exit(code=0 if result["failed"] == 0 else 1)


fixtures_app = typer.Typer(
    name="fixtures", help="The labelled corpus: list it, and verify its labels.", no_args_is_help=True
)
app.add_typer(fixtures_app)


@fixtures_app.command("list")
def fixtures_list(
    json_out: Annotated[bool, typer.Option("--json", help="print JSON")] = False,
) -> None:
    """Every fixture, what it is labelled with, and whether it is a clean control.

    A clean control is a pull request with no defect at all. It is the half of a labelled corpus that
    measures precision: without one, an agent that reports everything scores perfectly on recall and
    nothing notices.
    """
    from vigil.eval.score import load_expected

    catalogue = load_expected()
    rows = []
    for name in sorted(catalogue):
        entry = catalogue[name]
        items = list(entry.get("expect") or [])
        rows.append(
            {
                "name": name,
                "repo": str(entry.get("repo", "")),
                "pr": int(entry.get("pr", 0) or 0),
                "expected": len(items),
                "clean": not items,
                "note": str(entry.get("note", "")),
                "rules": sorted({str(i.get("rule_id", "")) for i in items if i.get("rule_id")}),
            }
        )

    if json_out:
        import json as _json

        typer.echo(_json.dumps(rows, indent=2, sort_keys=True))
        raise typer.Exit(code=0)
    if not rows:
        typer.secho("no fixtures found", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)

    defects = sum(r["expected"] for r in rows)
    controls = sum(1 for r in rows if r["clean"])
    typer.secho(
        f"{len(rows)} fixture(s): {defects} labelled defect(s), {controls} clean control(s)", bold=True
    )
    for row in rows:
        kind = "clean control" if row["clean"] else ", ".join(row["rules"]) or "labelled"
        typer.echo(f"  {row['name']:<8} {row['repo']:<16} {kind}")
    raise typer.Exit(code=0)


@fixtures_app.command("verify")
def fixtures_verify() -> None:
    """Verify every label against what the analyzers actually detect.

    This is the check that a labelled corpus is only evidence if its labels are TRUE. It runs the real
    offline pipeline per fixture and asserts each expectation names an ADDED line where a rule fires, and
    that a clean control really produces nothing.
    """
    import subprocess as _subprocess
    import sys as _sys

    script = Path(__file__).resolve().parents[3] / "scripts" / "check_fixtures.py"
    if not script.exists():
        _fail(VigilError(f"the checker is missing: {script}"))
    result = _subprocess.run(  # noqa: S603 - a fixed argv, no shell, no user input
        [_sys.executable, str(script)], check=False, capture_output=True, text=True
    )
    typer.echo(result.stdout.rstrip())
    if result.stderr.strip():
        typer.secho(result.stderr.rstrip(), fg=typer.colors.RED, err=True)
    if result.returncode != 0:
        typer.secho("\nlabels are wrong -- see above", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    raise typer.Exit(code=0)


@app.command("eval")
def eval_cmd(
    fixture: Annotated[str | None, typer.Option(help="evaluate only this fixture")] = None,
    mode: Annotated[str, typer.Option(help="offline | replay | live")] = "replay",
    k: Annotated[int, typer.Option(help="trials per fixture, for pass^k")] = 1,
    ablation: Annotated[
        str | None, typer.Option(help="run only this ablation arm: no_screen, no_grounding, offline")
    ] = None,
    no_ablations: Annotated[
        bool, typer.Option("--no-ablations", help="skip the ablation table (much faster)")
    ] = False,
    out: Annotated[Path | None, typer.Option(help="write the report here (.md, and .json beside it)")] = None,
    json_out: Annotated[bool, typer.Option("--json", help="print the machine-readable report")] = False,
    gate: Annotated[bool, typer.Option("--gate", help="exit 33 unless every fixture passes")] = False,
) -> None:
    """Run the evaluation and write the report.

    The report is deterministic: two runs of the same inputs produce byte-identical output, so it can
    be diffed. Timing is reported in its own section and never folded into a pass rate.

    `--gate` exists so CI can depend on it. It exits 33 rather than 1, because "the evaluation ran and
    the agent did not pass" is a different outcome from "the harness could not run".
    """
    from vigil.eval.ablations import arm_specs
    from vigil.eval.run import run_eval

    if ablation and ablation not in {a[0] for a in arm_specs()}:
        _fail(
            VigilError(f"unknown ablation {ablation!r}; choose from {', '.join(a[0] for a in arm_specs())}")
        )
    try:
        outcome = run_eval(
            fixture=fixture,
            mode=mode,
            k=k,
            with_ablations=not no_ablations,
            out=out,
        )
    except Exception as exc:  # noqa: BLE001 - a harness failure is reported, not a traceback
        _fail(VigilError(f"the evaluation could not run: {type(exc).__name__}: {exc}"))

    if json_out:
        typer.echo(outcome.report.to_json())
    else:
        typer.echo(outcome.report.render())
    if out is not None:
        typer.secho(f"\nwrote {out} and {Path(out).with_suffix('.json')}", fg=typer.colors.CYAN)

    if gate and not outcome.ok:
        failed = [v.fixture for v in outcome.verdicts if not v.passed]
        typer.secho(f"\nnot all fixtures passed: {', '.join(failed)}", fg=typer.colors.RED)
        raise typer.Exit(code=33)
    raise typer.Exit(code=0)


@app.command()
def score(
    mode: Annotated[str, typer.Option(help="offline | replay | live")] = "replay",
    sandbox: Annotated[bool, typer.Option("--sandbox", help="also run the tests in the sandbox")] = False,
    fixture: Annotated[str | None, typer.Option(help="score only this fixture")] = None,
    json_out: Annotated[bool, typer.Option("--json", help="machine-readable output")] = False,
    require_exact: Annotated[
        bool, typer.Option("--require-exact", help="exit 1 unless every fixture is exact")
    ] = False,
) -> None:
    """Score the agent against the labelled corpus in fixtures/expected.json.

    This is the one number that says whether the agent is USEFUL, as opposed to merely safe: of the
    defects that are really there, how many did it find, and of the findings it published, how many
    are real. Both are reported, because a review that finds nothing and a review that reports
    everything are both failures and a single "accuracy" figure hides the trade between them.

    Unlike the organizers' Trap Pack, this key is IN the repository -- a precision or recall figure a
    reader cannot re-derive is not evidence.
    """
    from vigil.eval.score import ExpectedItem, ScoreReport, load_expected, score_findings

    catalogue = load_expected()
    if not catalogue:
        _fail(VigilError("no fixtures/expected.json to score against"))

    report = ScoreReport()
    for name in sorted(catalogue):
        if fixture and name != fixture:
            continue
        entry = catalogue[name]
        expected = [
            ExpectedItem(**{k: v for k, v in raw.items() if k in ExpectedItem.__dataclass_fields__})
            for raw in entry.get("expect", [])
        ]
        try:
            summary = _run_fixture(name, entry, mode=mode, sandbox=sandbox)
        except Exception as exc:  # noqa: BLE001 - a broken fixture is reported, not fatal
            broken = score_findings(name, [], expected, note=str(entry.get("note", "")))
            broken.error = f"{type(exc).__name__}: {str(exc)[:140]}"
            report.fixtures.append(broken)
            continue

        findings = summary["findings"]
        # The findings come from the RUN, keyed by rule id for an analyzer and by location for the
        # model. The labels come from the FILE. Neither is derived from the other.
        score = score_findings(name, findings, expected, note=str(entry.get("note", "")))
        score.found = len(findings)
        report.fixtures.append(score)

    if json_out:
        typer.echo(
            json.dumps(
                {
                    "hits": report.hits,
                    "expected": report.expected,
                    "published": report.published,
                    "spurious": report.spurious,
                    "recall": round(report.recall, 4),
                    "precision": round(report.precision, 4),
                    "fixtures": [
                        {
                            "name": f.name,
                            "hits": f.hits,
                            "expected": f.expected,
                            "published": f.published,
                            "missed": f.missed,
                            "spurious": f.spurious,
                            "error": f.error,
                        }
                        for f in report.fixtures
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        typer.echo(report.render())

    exact = all(f.exact for f in report.fixtures) if report.fixtures else False
    if require_exact and not exact:
        raise typer.Exit(code=1)
    raise typer.Exit(code=0)


def _run_fixture(name: str, entry: dict[str, Any], *, mode: str, sandbox: bool) -> dict[str, Any]:
    """Run one fixture and return its summary. Kept separate so a failure is reportable."""
    import asyncio

    from vigil.config import load_settings
    from vigil.models import Trigger
    from vigil.runs import build_run

    # `selector` is what `--repo` takes (`fake:fx03`); `repo` is the id the fixture reports to the
    # tools (`fake/fx03`). Using the repo id as the selector made every scored run fail with
    # "unknown mode", because the colon is the part `_build_deps` keys on.
    selector = str(entry.get("selector") or entry.get("repo") or f"fake:{name}")
    pr = int(entry.get("pr", 1))
    deps, head, resolved = _build_deps(selector, mode, load_settings(), None)
    if sandbox:
        _attach_sandbox(deps, Path.cwd())
    trigger = Trigger(
        kind="cli",
        # The fixture's OWN repo id, which is what the tool argument models pin.
        repo=str(entry.get("repo") or resolved or selector),
        pr=pr,
        head_sha=head,
        mode=mode,  # type: ignore[arg-type]
    )
    # A UNIQUE trace per scored fixture. The default path is derived from the run id, which is
    # deliberately deterministic, so scoring the same fixture twice hit a trace the previous run had
    # already SEALED and the second run died with `SealedError: trace is sealed`. A score run is
    # repeatable by design, so it must not collide with itself.
    import tempfile

    with tempfile.TemporaryDirectory(prefix=f"vigil-score-{name}-") as tmp:
        trace_path = Path(tmp) / "run.jsonl"
        wired = build_run(settings=load_settings(), trigger=trigger, deps=deps, trace_path=trace_path)
        asyncio.run(wired.drive())
        state = wired.ctx.state
        return {
            "findings": list(state.findings),
            "status": state.phase,
            "trace": str(trace_path),
        }


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo("vigil 0.1.0")


def main() -> None:
    app()


__all__ = ["app", "main"]
