"""Dependency-inversion seams (MOD-00 §5) plus the L1 hook protocols.

Everything the orchestrator talks to is a Protocol here, so the test suite can drive the whole
pipeline with fakes and no network, no Docker and no keys. Each protocol has at least two
implementations in the tree (real adapter + fake), which is what makes the offline suite possible.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from vigil.models import (
    CIState,
    Finding,
    PRSnapshot,
    ReviewDraft,
    ReviewHandle,
)

if TYPE_CHECKING:  # structural only: keep this module importable in any order
    from vigil.cancel import CancelToken
    from vigil.events import Event


@runtime_checkable
class Clock(Protocol):
    """Time source. ``FixedClock`` replaces it for byte-identical replay."""

    def now_iso(self) -> str: ...
    def mono_ns(self) -> int: ...


@runtime_checkable
class Provider(Protocol):
    """An LLM backend: Anthropic-compatible, cassette replay, offline or Adaption."""

    name: str

    async def complete(self, req: Any, *, cancel: "CancelToken") -> Any: ...


@runtime_checkable
class ForgeClient(Protocol):
    """A code host. ``FakeGitHub`` is the default in tests and in replay mode."""

    async def get_pr(self, repo: str, pr: int) -> PRSnapshot: ...
    async def get_file(self, repo: str, sha: str, path: str) -> bytes | None: ...
    async def get_ci_logs(self, repo: str, sha: str) -> CIState: ...
    async def whoami(self) -> str: ...
    async def permission_of(self, repo: str, user: str) -> str: ...
    async def find_marker(self, repo: str, pr: int, marker: str) -> bool: ...
    async def create_pending_review(self, draft: ReviewDraft) -> ReviewHandle: ...
    async def submit_review(
        self,
        handle: ReviewHandle,
        body: str,
        *,
        accept_heads: frozenset[str] = frozenset(),
        commit_gate: Any = None,
    ) -> ReviewHandle: ...
    async def delete_pending_review(self, handle: ReviewHandle) -> None: ...
    async def push_commit(
        self,
        repo: str,
        branch: str,
        parent_sha: str,
        files: dict[str, bytes],
        message: str,
        *,
        commit_gate: Any = None,
    ) -> str: ...
    async def open_pr(self, repo: str, head: str, base: str, title: str, body: str) -> int: ...
    async def add_labels(self, repo: str, pr: int, labels: list[str]) -> None: ...
    async def request_reviewers(self, repo: str, pr: int, users: list[str]) -> None: ...
    async def upsert_check_run(self, repo: str, sha: str, run: Any) -> str: ...
    async def open_issue(self, repo: str, title: str, body: str) -> int: ...
    def bind(self, cancel: "CancelToken" | None) -> "ForgeClient": ...


@runtime_checkable
class Sandbox(Protocol):
    """Where untrusted head code runs. ``DockerSandbox`` / ``ProcessSandbox`` / ``RecordedSandbox``."""

    kind: str

    async def prepare(self, repo_dir: Path, sha: str) -> Any: ...
    async def exec(
        self,
        ws: Any,
        argv: list[str],
        *,
        timeout_s: float,
        cancel: "CancelToken",
        max_output: int = 2_000_000,
    ) -> Any: ...
    async def kill_all(self, reason: str) -> list[Any]: ...
    async def close(self) -> None: ...


@runtime_checkable
class Analyzer(Protocol):
    """A deterministic check (ruff, secrets, paths, size, dependencies, migrations)."""

    name: str
    languages: frozenset[str]
    needs_sandbox: bool

    async def run(self, ws: Any, pr: PRSnapshot, cfg: Any, *, cancel: "CancelToken") -> list[Finding]: ...


@runtime_checkable
class TraceSink(Protocol):
    """The audit trail. ``record`` is synchronous and writer-first by contract."""

    def record(self, kind: str, phase: str, data: dict[str, Any], *, sync: bool = False) -> None: ...
    def seal(self, status: str) -> Any: ...


@runtime_checkable
class EventBus(Protocol):
    """In-process fan-out for Mission Control. ``publish`` never raises into the writer."""

    def publish(self, ev: "Event") -> None: ...
    def subscribe(self, run_id: str | None, since_seq: int = 0) -> Any: ...


@runtime_checkable
class RunStore(Protocol):
    """Durable run state: checkpoints, the effects ledger, effects and control rows."""

    def set_status(self, run_id: str, status: str, reason: str | None = None, **kw: Any) -> None: ...
    def begin_effect(self, idem_key: str, **kw: Any) -> None: ...
    def record_effect(self, idem_key: str, **kw: Any) -> None: ...
    def fail_effect(self, idem_key: str, reason: str, **kw: Any) -> None: ...
    def effect_state(self, idem_key: str) -> str | None: ...
    def post_control(self, run_id: str, action: str, channel: str, reason: str = "", **kw: Any) -> None: ...
    def poll_control(self, run_id: str) -> Any: ...
    def charge_daily(self, day: str, usd: Any) -> None: ...
    def cost_since(self, ts: str) -> Any: ...


@runtime_checkable
class PolicyEngine(Protocol):
    """Pure, synchronous and total: every call gets a decision, default DENY."""

    def check(self, spec: Any, call: Any, ctx: Any, *, args: Any) -> Any: ...


@runtime_checkable
class FaultHook(Protocol):
    """Chaos injection. L2 adapters receive this by dependency injection."""

    def maybe_inject(self, point: str) -> None: ...


@runtime_checkable
class PhaseObserver(Protocol):
    """Called after each ``phase_enter``. Must never fail a run (3 s timeout)."""

    def on_phase(self, ctx: Any, phase: str) -> Any: ...


@runtime_checkable
class Redactor(Protocol):
    """Redacts secrets before hashing. Owned by MOD-12, at layer L2."""

    def redact_text(self, text: str) -> str: ...
    def redact_obj(self, value: Any) -> Any: ...


__all__ = [
    "Analyzer",
    "Clock",
    "EventBus",
    "FaultHook",
    "ForgeClient",
    "PhaseObserver",
    "PolicyEngine",
    "Provider",
    "Redactor",
    "RunStore",
    "Sandbox",
    "TraceSink",
]
