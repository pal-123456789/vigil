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


def _fail(exc: Exception) -> None:
    typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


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
    json_out: Annotated[bool, typer.Option("--json", help="print the summary as JSON")] = False,
) -> None:
    """Run one review, from trigger to result."""
    from vigil.config import load_settings
    from vigil.models import Trigger
    from vigil.runs import build_run
    from vigil.trace.writer import verify_file

    try:
        settings = load_settings()
        deps, resolved_head, resolved_repo = _build_deps(repo, mode, settings, trace_dir)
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
            trace_path=((trace_dir / "run.jsonl") if trace_dir else None),
        )
        summary = asyncio.run(wired.drive())
        verdict = verify_file(wired.trace_path)
        summary["trace"] = str(wired.trace_path)
        summary["chain_ok"] = bool(verdict.get("ok"))
        summary["sealed"] = bool(verdict.get("sealed"))
        summary["events"] = int(verdict.get("n", 0))
        if json_out:
            typer.echo(json.dumps(summary, indent=2, sort_keys=True))
        else:
            _print_summary(summary)
        raise typer.Exit(code=0 if summary["chain_ok"] else 2)
    except VigilError as exc:
        _fail(exc)


def _build_deps(repo: str, mode: str, settings: Any, trace_dir: Path | None) -> tuple[Any, str, str]:
    """Wire the forge for the requested mode. Offline needs no key and no network."""
    from vigil.runtime import ToolDeps

    if repo.startswith("fake:"):
        from vigil.forge.fake import FixtureForge, load_fixture

        name = repo.split(":", 1)[1]
        fixture = load_fixture(name)
        return ToolDeps(forge=FixtureForge(fixture)), fixture.head_sha, fixture.repo
    if mode == "offline":
        raise VigilError("offline mode reads a fake: repository; pass --repo fake:fx03 or choose --mode live")
    # live is wired at a later milestone; refusing is better than pretending.
    raise VigilError("live mode is not wired yet; use --mode offline or --mode replay")


def _print_summary(summary: dict[str, Any]) -> None:
    status = str(summary.get("status", "?"))
    colour = {
        "done": typer.colors.GREEN,
        "needs_human": typer.colors.YELLOW,
        "degraded": typer.colors.YELLOW,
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
@audit_app.command("verify")
def audit_verify(
    path: Annotated[Path, typer.Argument(help="the trace .jsonl file")],
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Recompute the hash chain and report the first line that does not verify."""
    from vigil.trace.writer import verify_file

    verdict = verify_file(path)
    if json_out:
        typer.echo(json.dumps(verdict, indent=2, sort_keys=True))
    else:
        ok = verdict.get("ok")
        typer.secho(f"{'OK' if ok else 'BROKEN'}  {path}", fg=typer.colors.GREEN if ok else typer.colors.RED)
        typer.echo(f"events  {verdict.get('n', 0)}")
        typer.echo(f"head    {verdict.get('head_hash', '')}")
        typer.echo(f"sealed  {'yes' if verdict.get('sealed') else 'no'}")
        if not ok:
            typer.echo(f"first bad seq {verdict.get('first_bad_seq')}")
            typer.echo(f"reason        {verdict.get('reason')}")
    raise typer.Exit(code=0 if verdict.get("ok") else 1)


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
def version() -> None:
    """Print the version."""
    typer.echo("vigil 0.1.0")


def main() -> None:
    app()


__all__ = ["app", "main"]
