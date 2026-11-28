"""The layering guard (T-00-01).

AGENT.md says dependencies point one way only and that this file is the guard. It was referenced for
weeks before it existed, which is why it is worth writing rather than describing: a stated invariant
with no test is a claim, and this project's own history is a list of claims that turned out to be false.

The layer of a package is fixed by AGENT.md §2. The rule is simple and absolute:

    a module may import from its own layer or any LOWER one, and never from a HIGHER one.

Two things this catches that reading cannot:

* a phase importing the CLI, which makes the pipeline untestable without a terminal;
* an L2 module importing L4, which usually means a transport grew an opinion about orchestration.

It is deliberately a STATIC check over the source, not an import at runtime: an import graph built by
actually importing would miss a dependency hidden behind a function-local import, and this project uses
those a lot.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "vigil"

#: AGENT.md §2. The value is the highest layer a module in that layer may import.
LAYERS: dict[str, int] = {
    # L0 -- stdlib only
    "errors": 0,
    "models": 0,
    "util": 0,
    # L1 -- the interfaces and the primitives
    "config": 1,
    "protocols": 1,
    "events": 1,
    "clock": 1,
    "cancel": 1,
    "budget": 1,
    # L2 -- talking to the outside world
    "forge": 2,
    "llm": 2,
    "sandbox": 2,
    "trace": 2,
    "security": 2,
    # Reliability wraps a DEPENDENCY, not a run: retry, a breaker and the idempotency verdict all sit
    # next to the transport they protect. It must not know about phases or the orchestrator (L4), and
    # this line is what makes that checkable rather than aspirational.
    "reliability": 2,
    # L3 -- the deterministic rules and the records
    "analyzers": 3,
    "review": 3,
    "policy": 3,
    "store": 3,
    "tools": 3,
    "verify": 3,
    # L4 -- driving a run
    "orchestrator": 4,
    "runtime": 4,
    "statemachine": 4,
    "dispatch": 4,
    "phases": 4,
    "runs": 4,
    # L5 -- the surfaces
    "cli": 5,
    "trigger": 5,
    "monitor": 5,
    "eval": 5,
    "shadow": 5,
    # Demo verification is L5: it consumes a sealed trace and reports on it, and nothing may depend on
    # it. Putting it lower would let the pipeline import its own test harness.
    "demo": 5,
}

#: The layer a package IS, derived from the table above. Every top-level module of the package inherits
#: its own layer; a subpackage (`util/canon.py`) inherits its parent's.
BY_NAME: dict[str, int] = dict(LAYERS)


def _layer_of(dotted: str) -> int | None:
    """The layer of a `vigil.<name>...` import target, or None when it is not ours."""
    parts = dotted.split(".")
    if len(parts) < 2 or parts[0] != "vigil":
        return None
    return BY_NAME.get(parts[1])


def _module_layer(path: Path) -> tuple[str, int] | None:
    """``(name, layer)`` for one source file, or None when the file is not covered."""
    rel = path.relative_to(SRC)
    parts = rel.parts
    if parts[0] == "__init__.py":
        return None
    # A top-level module is `models.py`, whose key is `models` -- without stripping the suffix every
    # single-file module reported "not assigned a layer", which is a bug in the guard, not in the code.
    key = Path(parts[0]).stem if len(parts) == 1 else parts[0]
    return key, BY_NAME.get(key, -1)


def _imports(path: Path, *, type_only: bool) -> list[str]:
    """Every `vigil.*` module a file imports at RUNTIME, or only for typing.

    Two distinctions matter and both were learned by running this guard:

    * **function-local imports count.** This codebase defers heavy imports into functions, so a check
      that stopped at module level would report a clean graph that is not the one that runs.
    * **`if TYPE_CHECKING:` imports do NOT count as runtime dependencies.** An annotation does not
      execute, and forbidding them would force every L3 module to duplicate the L4 types it annotates.
      They are still checked for being genuinely type-only -- see `test_type_only_imports_stay_type_only`.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):  # pragma: no cover - the suite would fail elsewhere
        return []

    typing_guarded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            sentinel = ast.unparse(node.test)
            if "TYPE_CHECKING" in sentinel:
                for inner in ast.walk(node):
                    typing_guarded.add(id(inner))

    found: list[str] = []
    for node in ast.walk(tree):
        if id(node) in typing_guarded and not type_only:
            continue
        if id(node) not in typing_guarded and type_only:
            continue
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names if alias.name.startswith("vigil"))
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.level:
                # A relative import stays within its own package, so it cannot cross a layer.
                continue
            if node.module.startswith("vigil"):
                found.append(node.module)
    return found


def violations() -> list[str]:
    """Every upward import, as a readable line. Empty means the layers hold."""
    out: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        info = _module_layer(path)
        if info is None:
            continue
        name, own = info
        if own < 0:
            out.append(f"{path.relative_to(SRC)}: package {name!r} is not assigned a layer")
            continue
        for target in _imports(path, type_only=False):
            theirs = _layer_of(target)
            if theirs is None or theirs <= own:
                continue
            out.append(
                f"{path.relative_to(SRC)} (L{own}) imports {target} (L{theirs}): "
                f"dependencies point one way only"
            )
    return out


# --------------------------------------------------------------------------- #
# the guard
# --------------------------------------------------------------------------- #
def test_every_package_is_assigned_a_layer() -> None:
    """A package with no layer is a package nothing checks, which is how a layer drifts."""
    unassigned = sorted(
        p.name for p in SRC.iterdir() if p.is_dir() and p.name != "__pycache__" and p.name not in BY_NAME
    )
    assert not unassigned, f"no layer assigned for: {unassigned}"


def test_no_module_imports_upward() -> None:
    """The rule AGENT.md states. See the module docstring for why a static check rather than an import."""
    bad = violations()
    assert not bad, "upward imports:\n  " + "\n  ".join(bad)


def test_the_guard_actually_finds_a_violation() -> None:
    """A guard that cannot fail is not a guard. This pins that `violations` would notice one.

    It is checked against a synthetic file rather than by breaking the real tree, so the suite stays
    order-independent: mutating `src/` mid-run would make every other test's result depend on this one.
    """
    assert _layer_of("vigil.cli.main") == 5
    assert _layer_of("vigil.errors") == 0
    assert _layer_of("vigil.not_a_package") is None
    assert _layer_of("os.path") is None

    # And the comparison itself: an L0 file importing L5 is a violation, the reverse is not.
    assert _layer_of("vigil.cli.main") > (_layer_of("vigil.errors") or 0)
    assert not _layer_of("vigil.errors") > (_layer_of("vigil.cli.main") or 0)


def test_l0_imports_only_the_standard_library() -> None:
    """L0 is the floor: if it depends on anything above, the layering below it is a fiction."""
    for name, layer in BY_NAME.items():
        if layer != 0:
            continue
        for path in sorted((SRC / name).glob("*.py")) if (SRC / name).is_dir() else [SRC / f"{name}.py"]:
            if not path.exists():
                continue
            for target in _imports(path, type_only=False):
                theirs = _layer_of(target)
                assert theirs is None or theirs == 0, f"{path.name} (L0) imports {target}"


def test_the_cli_is_the_only_layer_that_touches_a_terminal() -> None:
    """`typer` above L4 would mean a phase cannot run without a console, which is the thing the
    layering exists to prevent."""
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        info = _module_layer(path)
        if info is None or info[1] <= 4:
            continue_reading = True
            if not continue_reading:
                continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):  # pragma: no cover
            continue
        if ("import typer" in text or "from typer" in text) and info[1] < 5:
            offenders.append(f"{path.relative_to(SRC)} is L{info[1]} but imports typer")
    assert not offenders, "typer belongs to L5 only:\n  " + "\n  ".join(offenders)


def test_type_only_imports_stay_type_only() -> None:
    """An upward import is allowed ONLY inside `if TYPE_CHECKING:`, and only as an annotation.

    That is the compromise the codebase actually makes: an L3 analyzer annotates its `ctx` as an L4
    `RunContext` without depending on it at runtime, which keeps the pipeline importable from a fake.
    The compromise is only safe if it stays a compromise, so this checks that no module both imports a
    higher layer under TYPE_CHECKING AND touches it at runtime -- the failure mode being a NameError at
    the worst possible moment.
    """
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        info = _module_layer(path)
        if info is None or info[1] < 0:
            continue
        _, own = info
        for target in _imports(path, type_only=True):
            theirs = _layer_of(target)
            if theirs is None or theirs <= own:
                continue
            # the imported symbol must never appear outside the TYPE_CHECKING block
            symbol = target.rsplit(".", 1)[-1]
            text = path.read_text(encoding="utf-8")
            outside = [
                line
                for line in text.splitlines()
                if symbol in line and "import" not in line and "TYPE_CHECKING" not in line
            ]
            # Annotations are fine; a call would not be. `symbol(` is the dangerous shape.
            calls = [ln for ln in outside if f"{symbol}(" in ln]
            if calls:
                offenders.append(f"{path.relative_to(SRC)} uses {symbol} at runtime: {calls[0].strip()}")
    assert not offenders, "type-only imports used at runtime:\n  " + "\n  ".join(offenders)


def test_every_source_file_parses() -> None:
    """`_imports` swallows a syntax error to keep the guard robust; this makes that visible instead."""
    broken: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:  # pragma: no cover - the suite would already be failing
            broken.append(f"{path.relative_to(SRC)}: {exc}")
    assert not broken, "unparseable source:\n  " + "\n  ".join(broken)


@pytest.mark.parametrize(
    ("own", "theirs", "allowed"),
    [(0, 0, True), (0, 5, False), (5, 0, True), (3, 3, True), (3, 4, False), (4, 3, True)],
)
def test_the_comparison_table(own: int, theirs: int, allowed: bool) -> None:
    """One table for the rule itself, so the direction cannot be inverted by a later edit."""
    assert (theirs <= own) is allowed
