"""Configuration: the environment surface (MOD-00 §9, MOD-01 §9) and the repo policy file.

Two objects live here:

* :class:`Settings` -- the operator environment, loaded from ``os.environ`` plus a
  ``.env`` file by a ~30-line loader written for this project (no third-party
  settings library; MOD-00 §12 AUDIT C22). Every secret is a
  :class:`pydantic.SecretStr`, so it cannot be interpolated into a log or a trace
  by accident. Nothing in this module ever prints, logs or ``repr``s a value.
* :class:`RepoConfig` -- the ``.vigil.toml`` from the **base sha only** (MOD-00 §9,
  MOD-05 §5.1). Unknown sections and keys are rejected one key at a time and
  reported in ``overrides_rejected``; ``[budget]`` and friends are **lower-only**;
  allowlists are **subset-only**; the protected-path floor can never shrink.

:func:`load_repo_config` is **fail-closed** (MOD-05 §5.1): a file that cannot be
read, decoded or parsed returns defaults with ``autofix.enabled = False`` and
``push.mode = "never"`` plus the reason ``config_invalid`` -- it never raises
mid-run. It is a pure function of its arguments: it opens no socket and reads no
file other than the bytes handed to it.

The live LLM provider is Adaption, which is OpenAI-compatible; the key may also
live at ``~/.config/vigil/adaption.key`` (mode 0600). :func:`load_adaption_key`
reads that file only when it is called -- never at import.
"""

from __future__ import annotations

import os
import re
import stat
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import pathspec
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, SecretStr, ValidationError

from vigil.errors import ConfigError
from vigil.util.canon import digest_of

__all__ = [
    "ADAPTION_KEY_FILE",
    "BUILTIN_LABELS",
    "BUILTIN_PROTECTED",
    "BUILTIN_TRIGGER_EVENTS",
    "NET_ALLOW",
    "RESERVED_SETTINGS",
    "ConfigLoad",
    "RepoConfig",
    "Settings",
    "adaption_key_path",
    "load_adaption_key",
    "load_repo_config",
    "load_settings",
    "read_env_file",
    "resolve_adaption_key",
    "validate_protected_patterns",
]

# --------------------------------------------------------------------------- #
# constants                                                                   #
# --------------------------------------------------------------------------- #

#: Where the operator environment file lives (MOD-00 §9: "``.env``, loaded by
#: ``vigil.config``"). Values in it never override the real environment.
ENV_FILE_DEFAULT = ".env"

#: The Adaption key file (MOD-00 §12 D5b: "env file ``~/.config/vigil/adaption.key``").
ADAPTION_KEY_FILE = Path("~/.config/vigil/adaption.key")

#: Hosts ``fetch_url`` may reach (MOD-05 §5.8 step 10 / MOD-10 R-NET). A base
#: ``[net] allow`` list is intersected with this set, never unioned.
NET_ALLOW = frozenset({"api.github.com", "api.osv.dev", "raw.githubusercontent.com", "pypi.org"})

#: Labels a base config may add to a PR (MOD-00 §9 ``[labels] allow``).
BUILTIN_LABELS = (
    "vigil:risk-high",
    "vigil:risk-medium",
    "size/S",
    "size/M",
    "size/L",
    "size/XL",
    "flaky-ci",
    "vigil:needs-human",
)

#: Webhook events a base config may narrow to (MOD-04 §9.2 ``[triggers] events``).
BUILTIN_TRIGGER_EVENTS = ("opened", "synchronize", "reopened", "ready_for_review")

#: The protected-path floor (MOD-10 §5.4). Always on: a base ``[paths] protected``
#: list is unioned with it and can never remove an entry.
BUILTIN_PROTECTED = (
    ".github/**",
    ".gitlab-ci.yml",
    ".circleci/**",
    ".vigil.toml",
    ".gitattributes",
    ".gitmodules",
    ".git/**",
    "**/.git/**",
    "CODEOWNERS",
    "**/CODEOWNERS",
    ".pre-commit-config.yaml",
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/id_rsa*",
    "Dockerfile*",
    "**/Dockerfile*",
    "docker-compose*.yml",
    "Makefile",
    "**/Makefile",
    "setup.py",
    "setup.cfg",
    "noxfile.py",
    "tox.ini",
    "pyproject.toml",
    "requirements*.txt",
    "**/requirements*.txt",
    "package.json",
    "**/package.json",
    "**/*.lock",
    "poetry.lock",
    "uv.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "**/auth/**",
    "**/migrations/**",
    "**/secrets/**",
    "**/.ssh/**",
    ".devcontainer/**",
    ".vscode/**",
    "**/*.pth",
    "**/sitecustomize.py",
    "**/usercustomize.py",
    "pytest.ini",
    "**/action.y*ml",
    "Jenkinsfile",
    ".travis.yml",
    "azure-pipelines.yml",
    ".gitlab/**",
    ".buildkite/**",
    ".envrc",
    "**/.npmrc",
    "**/.pypirc",
    ".husky/**",
)

#: MOD-00 §9 ``[paths] protected`` default (the repo's own additions).
DEFAULT_PROTECTED = (
    ".github/**",
    "**/auth/**",
    ".env*",
    "Dockerfile",
    "migrations/**",
    ".vigil.toml",
)

#: MOD-00 §9 ``[paths] ignore`` default.
DEFAULT_PATH_IGNORE = ("**/vendor/**", "**/*.min.js", "**/*.lock")

#: MOD-00 §9 ``[autofix] kinds`` default.
DEFAULT_AUTOFIX_KINDS = ("ruff_safe_fix", "format", "unused_import", "missing_fixture")

#: MOD-05 §4.3 ``GatherCaps.config_bytes``: a larger base config fails closed.
CONFIG_BYTES_MAX = 65_536

#: MOD-00 §12 REVIEW R04: ``vigil.limits`` owns the anomaly thresholds and an env
#: override may only lower them.
MAX_DENIALS_CEILING = 8

#: MOD-05 §9 ``[gather]`` ceilings.
GATHER_MAX_COMMENTS_CEILING = 20
GATHER_CONTEXT_TOKENS_CEILING = 24_000

#: MOD-00 §12 REVIEW R06: the one abstain threshold.
ABSTAIN_Q_CEILING = 0.40

#: MOD-06 §12: at most three analyzers in parallel (LOW-RAM profile).
ANALYZERS_MAX_PARALLEL_CEILING = 3

_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOML_POSITION = re.compile(r"\(at line (\d+), column (\d+)\)")
_UNSAFE_TEXT = re.compile(r"[^A-Za-z0-9_.:@-]")

# ``VIGIL_OPERATOR_KEY`` / ``VIGIL_OPERATOR_KEY_FILE`` are deliberately absent:
# MOD-00 §9 and MOD-10 §9 say the runner never reads them; only ``vigil approve``
# does, straight from ``os.environ``.

# --------------------------------------------------------------------------- #
# shared field types                                                          #
# --------------------------------------------------------------------------- #


def _expand_user(raw: Any) -> Any:
    """``~/.vigil`` -> an absolute path (MOD-00 §9 ``VIGIL_HOME``)."""
    if isinstance(raw, str):
        return Path(raw).expanduser()
    return raw


def _as_tuple(raw: Any) -> Any:
    """A comma-separated environment value becomes a tuple of stripped items."""
    if isinstance(raw, str):
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    return raw


def _blank_is_none(raw: Any) -> Any:
    """``KEY=`` in a dotenv file means "unset", not "empty secret"."""
    if isinstance(raw, str) and not raw.strip():
        return None
    return raw


#: A filesystem path with ``~`` expanded.
PathField = Annotated[Path, BeforeValidator(_expand_user)]

#: A comma-separated environment list (``VIGIL_ALLOWED_REPOS=o/a,o/b``).
CsvList = Annotated[tuple[str, ...], BeforeValidator(_as_tuple)]

#: A secret that may be absent. ``SecretStr`` keeps it out of logs and reprs.
OptionalSecret = Annotated[SecretStr | None, BeforeValidator(_blank_is_none)]


def _sanitize(text: str) -> str:
    """ASCII-only, <= 120 chars (MOD-05 §5.1 ``sanitize``), for untrusted names.

    Only ever applied to a section or key *name* -- never to a value -- so a
    hostile ``.vigil.toml`` cannot smuggle text (or a secret) into the trace
    through ``overrides_rejected``.
    """
    return _UNSAFE_TEXT.sub("?", str(text))[:120]


def _clip(text: str) -> str:
    """Cap a human-readable reject reason at 120 chars."""
    return str(text)[:120]


# --------------------------------------------------------------------------- #
# Settings -- the operator environment (MOD-00 §9, MOD-01 §9, MOD-04 §9.1)     #
# --------------------------------------------------------------------------- #


def _env_alias(field_name: str) -> str:
    """``max_concurrent_runs`` -> ``VIGIL_MAX_CONCURRENT_RUNS``."""
    return f"VIGIL_{field_name.upper()}"


class Settings(BaseModel):
    """Frozen operator settings.

    Field names are the environment names lower-cased, minus the ``VIGIL_`` prefix;
    a handful of vendor variables (``ADAPTION_*``, ``GITHUB_*``) carry explicit
    aliases. ``extra="ignore"`` means an unrelated environment (``PATH`` and
    friends) is not an error, and unknown ``VIGIL_*`` variables are ignored rather
    than silently accepted as data.

    Secrets are :class:`pydantic.SecretStr`; use :meth:`public_summary` for
    anything that reaches a log, an event or a trace.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        populate_by_name=True,
        alias_generator=_env_alias,
    )

    # -- runtime ---------------------------------------------------------- #
    mode: Literal["replay", "live", "offline"] = "replay"
    forge: Literal["fake", "github"] = "fake"
    home: PathField = Field(default_factory=lambda: Path.home() / ".vigil")
    trace_dir: PathField = Field(default_factory=lambda: Path("traces"))
    fixed_clock: bool = False
    log_level: str = "INFO"
    chaos: str = ""
    in_container: bool = False
    profile: Literal["local", "playground"] = "local"
    public_url: str | None = None
    commit_email: str | None = None

    # -- LLM: Adaption (OpenAI-compatible), MOD-00 §12 D5/D5b --------------- #
    adaption_api_key: OptionalSecret = Field(default=None, validation_alias="ADAPTION_API_KEY")
    adaption_base_url: str = Field(
        default="https://api.prod.adaptionlabs.ai/api/v1", validation_alias="ADAPTION_BASE_URL"
    )
    model_analyze: str = "glm-5.3-flash"
    model_fast: str = "glm-5.3-flash"
    model_deep: str = "glm-5.3-flash"

    # -- forge ------------------------------------------------------------- #
    github_token: OptionalSecret = Field(default=None, validation_alias="GITHUB_TOKEN")
    github_app_id: int | None = Field(default=None, validation_alias="GITHUB_APP_ID")
    github_app_client_id: str | None = Field(default=None, validation_alias="GITHUB_APP_CLIENT_ID")
    github_app_private_key_path: PathField | None = Field(
        default=None, validation_alias="GITHUB_APP_PRIVATE_KEY_PATH"
    )
    github_webhook_secret: OptionalSecret = Field(default=None, validation_alias="GITHUB_WEBHOOK_SECRET")
    webhook_secret_previous: OptionalSecret = None
    bot_login: str | None = None
    allowed_repos: CsvList = ()
    public_mc: bool = False
    webhook_ip_allowlist: bool = False

    # -- server / admission (MOD-04 §9.1) ---------------------------------- #
    monitor_port: int = 8700
    queue_max: int = 20
    webhook_max_bytes: int = 5_242_880
    rate_user_per_hour: int = 10
    rate_user_per_day: int = 50
    rate_repo_per_hour: int = 60

    # -- budget & limits (MOD-00 §3 BudgetLimits, MOD-01 §9) --------------- #
    budget_usd: float = 0.50
    daily_budget_usd: float = 5.00
    min_run_usd: float = 0.05
    max_steps: int = 60
    max_tool_calls: int = 80
    max_llm_calls: int = 30
    max_tokens_in: int = 300_000
    max_tokens_out: int = 60_000
    max_sandbox_s: int = 300
    max_comments: int = 12
    max_pushes: int = 1
    max_wall_s: int = 600
    wall_grace_s: int = 60
    kill_grace_s: int = 5
    max_parallel: int = 4
    max_concurrent_runs: int = 1
    max_runs: int = 2
    max_denials: int = MAX_DENIALS_CEILING
    reserve_tool_calls: int = 6
    max_changed_lines: int = 2_000
    max_files: int = 100

    # -- store / durability (MOD-01 §9) ------------------------------------ #
    db_busy_ms: int = 5_000
    durability: Literal["process", "power"] = "process"
    lease_s: int = 10
    lease_renew_s: int = 2
    heartbeat_s: float = 1.0
    compensation_timeout_s: int = 10

    # -- sandbox (MOD-00 §9 LOW-RAM profile, MOD-08 §12) ------------------- #
    sandbox: Literal["auto", "docker", "process"] = "auto"
    docker_image: str = "vigil/sandbox-py:0.1"
    pool_size: int = 1
    sandbox_memory: str = "768m"
    sandbox_memory_swap: str = "1g"
    sandbox_cpus: int = 2
    sandbox_pids_limit: int = 256

    # -- gather & egress (MOD-05 §9) --------------------------------------- #
    gather_max_files: int = 300
    gather_max_changed_lines: int = 20_000
    gather_context_tokens: int = GATHER_CONTEXT_TOKENS_CEILING
    gather_max_fragments: int = 64
    gather_body_kb: int = 8
    gather_comment_kb: int = 2
    gather_ci_job_kb: int = 6
    gather_max_comments: int = GATHER_MAX_COMMENTS_CEILING
    gather_max_commits: int = 30
    gather_max_ci_jobs: int = 3
    fetch_enabled: bool = True
    fetch_max: int = 3
    fetch_max_kb: int = 512
    fetch_timeout_s: int = 15
    fake_web_root: PathField = Field(default_factory=lambda: Path("fixtures/web"))
    estimate_bytes_per_token: float = 2.0

    # ------------------------------------------------------------------ #
    # views                                                               #
    # ------------------------------------------------------------------ #
    @property
    def effective_max_concurrent_runs(self) -> int:
        """The queue-worker cap: ``min(VIGIL_MAX_CONCURRENT_RUNS, VIGIL_MAX_RUNS)``.

        MOD-00 §9's LOW-RAM profile says one worker; MOD-01 §9 names the same knob
        ``MAX_RUNS`` with a default of two. Taking the minimum keeps the stricter
        reading, and no base config can widen it (limits are lower-only).
        """
        return min(self.max_concurrent_runs, self.max_runs)

    @property
    def adaption_key_present(self) -> bool:
        return self.adaption_api_key is not None

    @property
    def github_token_present(self) -> bool:
        return self.github_token is not None

    def public_summary(self) -> dict[str, Any]:
        """A log-safe view: presence booleans instead of secret values.

        This is the only shape allowed to reach a log line, an event or a trace.
        """
        return {
            "mode": self.mode,
            "forge": self.forge,
            "profile": self.profile,
            "fixed_clock": self.fixed_clock,
            "budget_usd": self.budget_usd,
            "daily_budget_usd": self.daily_budget_usd,
            "max_concurrent_runs": self.effective_max_concurrent_runs,
            "sandbox": self.sandbox,
            "docker_image": self.docker_image,
            "model_analyze": self.model_analyze,
            "model_fast": self.model_fast,
            "model_deep": self.model_deep,
            "adaption_host": _host_of(self.adaption_base_url),
            "adaption_key_present": self.adaption_key_present,
            "github_token_present": self.github_token_present,
            "webhook_secret_present": self.github_webhook_secret is not None,
        }


def _host_of(url: str) -> str:
    """The host of a base URL (never the whole URL, which can carry a token)."""
    text = url.strip()
    for prefix in ("https://", "http://"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break
    return text.split("/", 1)[0].split("@")[-1]


#: Settings that are DECLARED (they parse, validate and appear in the spec) but that no code reads yet.
#: Setting one changes nothing, and the README says so. It is a list rather than a comment because
#: tests/unit/test_settings_are_consumed.py recomputes the real set from the source: a new setting that
#: nothing reads, or a reserved one that gets wired without leaving this list, fails the suite. Until
#: 29 Nov the count was 51 of 82, and three of them were operator-facing knobs that silently did
#: nothing (VIGIL_BUDGET_USD, VIGIL_DAILY_BUDGET_USD, VIGIL_MONITOR_PORT) -- those are wired now.
RESERVED_SETTINGS: frozenset[str] = frozenset(
    {
        # deployment / identity, for the GitHub App build (the token build needs none of these)
        "log_level",
        "in_container",
        "profile",
        "public_url",
        "commit_email",
        "bot_login",
        "github_app_id",
        "github_app_client_id",
        "github_app_private_key_path",
        # the webhook server reads its secret from the variable named by --secret-var instead
        "github_webhook_secret",
        "webhook_secret_previous",
        "allowed_repos",
        "public_mc",
        "webhook_ip_allowlist",
        "queue_max",
        "webhook_max_bytes",
        "rate_user_per_hour",
        "rate_user_per_day",
        "rate_repo_per_hour",
        # scheduling and leases for a multi-run service
        "min_run_usd",
        "wall_grace_s",
        "kill_grace_s",
        "max_concurrent_runs",
        "reserve_tool_calls",
        "lease_renew_s",
        "heartbeat_s",
        "pool_size",
        # the container's limits are pinned hardening constants (sandbox/docker.py), not tunable
        "sandbox_memory",
        "sandbox_memory_swap",
        "sandbox_cpus",
        "sandbox_pids_limit",
        # context gathering beyond the diff and CI (comments, commits, linked docs, web fetch)
        "gather_max_files",
        "gather_max_changed_lines",
        "gather_context_tokens",
        "gather_max_fragments",
        "gather_body_kb",
        "gather_comment_kb",
        "gather_ci_job_kb",
        "gather_max_comments",
        "gather_max_commits",
        "gather_max_ci_jobs",
        "fetch_enabled",
        "fetch_max",
        "fetch_max_kb",
        "fetch_timeout_s",
        "fake_web_root",
        # model routing and estimation not yet used
        "model_deep",
        "estimate_bytes_per_token",
    }
)


# --------------------------------------------------------------------------- #
# the environment loader (own, ~30 lines: MOD-00 §12 AUDIT C22)                #
# --------------------------------------------------------------------------- #


def read_env_file(path: str | os.PathLike[str] | Path) -> dict[str, str]:
    """Parse a dotenv-style file into a mapping.

    ``KEY=VALUE`` per line; ``#`` comments, blank lines and lines without ``=`` are
    skipped; ``export KEY=VALUE`` is accepted; one layer of matching single or
    double quotes is stripped. A missing or unreadable file is simply ``{}``.

    The returned values are secrets as often as not, so callers must never log
    them.
    """
    values: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return values
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, sep, value = line.partition("=")
        if not sep:
            continue
        name = name.strip()
        if not _ENV_KEY.match(name):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[name] = value
    return values


def _first_error(exc: ValidationError) -> tuple[str, str]:
    """``(field, reason)`` for :class:`ConfigError`; never echoes the value.

    ``str(exc)`` is never used: pydantic's message embeds the offending input,
    which for this model may be an API key.
    """
    errors = exc.errors()
    if not errors:
        return ("settings", "invalid")
    first = errors[0]
    location = ".".join(str(part) for part in first.get("loc", ())) or "settings"
    return (location, str(first.get("type", "invalid")))


def load_settings(
    env: Mapping[str, str] | None = None,
    *,
    dotenv_path: str | os.PathLike[str] | None = None,
) -> Settings:
    """Build :class:`Settings` from the environment, then a ``.env`` file.

    ``env=None`` (production) reads :data:`os.environ` and falls back to ``./.env``
    for names that are not already set: the real environment wins, and the file
    can never overwrite it. ``env=<mapping>`` (tests, embedding) uses that mapping
    instead and reads no file at all unless ``dotenv_path`` is given, so a test can
    never pick up the developer's real credentials by accident.

    A malformed value raises :class:`ConfigError` naming the field; the value
    itself is never part of the message.
    """
    if env is None:
        merged: dict[str, str] = dict(os.environ)
        dotenv = Path(dotenv_path) if dotenv_path is not None else Path(ENV_FILE_DEFAULT)
        for name, value in read_env_file(dotenv).items():
            merged.setdefault(name, value)
    else:
        if not isinstance(env, Mapping):
            raise ConfigError("env", "env must be a mapping of str to str")
        merged = {str(name): value for name, value in env.items() if isinstance(value, str)}
        if dotenv_path is not None:
            for name, value in read_env_file(Path(dotenv_path)).items():
                merged.setdefault(name, value)
    try:
        settings = Settings.model_validate(merged)
    except ValidationError as exc:
        raise ConfigError(*_first_error(exc)) from None
    if settings.max_denials > MAX_DENIALS_CEILING:
        # MOD-00 §12 REVIEW R04: an env override may only lower the threshold.
        settings = settings.model_copy(update={"max_denials": MAX_DENIALS_CEILING})
    return settings


# --------------------------------------------------------------------------- #
# the Adaption key file (read on demand, never at import)                      #
# --------------------------------------------------------------------------- #


def adaption_key_path() -> Path:
    """``~/.config/vigil/adaption.key``, with ``~`` expanded."""
    return Path(ADAPTION_KEY_FILE).expanduser()


def load_adaption_key(path: str | os.PathLike[str] | None = None) -> SecretStr | None:
    """Read the Adaption key from ``path`` (default :func:`adaption_key_path`).

    Returns ``None`` when the file is missing, is not a regular file, is empty or
    is not private: the key file must be mode 0600 (MOD-00 §12 D5), so anything
    group- or world-accessible is refused rather than trusted. The value is
    returned as a :class:`SecretStr` and is never logged, echoed or raised.
    """
    target = Path(path) if path is not None else adaption_key_path()
    try:
        info = target.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if info.st_mode & 0o077:
        return None
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    key = text.strip()
    return SecretStr(key) if key else None


def resolve_adaption_key(
    settings: Settings | None = None, path: str | os.PathLike[str] | None = None
) -> SecretStr | None:
    """The environment key if present, else the key file, else ``None``.

    Reading the file happens here and only here -- never at import time.
    """
    active = settings if settings is not None else load_settings()
    if active.adaption_api_key is not None:
        return active.adaption_api_key
    return load_adaption_key(path)


# --------------------------------------------------------------------------- #
# RepoConfig -- .vigil.toml (base sha only)                                    #
# --------------------------------------------------------------------------- #

_SECTION = ConfigDict(extra="forbid", frozen=True, strict=True)


class ReviewSection(BaseModel):
    """MOD-00 §9 ``[review]`` plus the add-only keys registered by MOD-07/MOD-10."""

    model_config = _SECTION

    languages: list[str] = Field(default_factory=lambda: ["python"])
    max_comments: int = 12
    min_severity_inline: Literal["info", "low", "medium", "high", "critical"] = "medium"
    min_confidence: float | None = None
    max_comments_per_file: int | None = None
    objectives: list[str] = Field(default_factory=list)
    critique: bool | None = None
    max_chunks: int | None = None
    min_coverage: float | None = None
    link_allowlist: list[str] = Field(default_factory=list)
    reviewers: list[str] = Field(default_factory=list)
    request_codeowners: bool | None = None
    inline_suggestions: bool | None = None


class PathsSection(BaseModel):
    """MOD-00 §9 ``[paths]``; MOD-03 registers ``generated`` as add-only."""

    model_config = _SECTION

    protected: list[str] = Field(default_factory=lambda: list(DEFAULT_PROTECTED))
    ignore: list[str] = Field(default_factory=lambda: list(DEFAULT_PATH_IGNORE))
    generated: list[str] = Field(default_factory=list)


class TestsSection(BaseModel):
    """MOD-00 §9 ``[tests]``; MOD-08 registers ``runner``/``deps``/``requirements``."""

    model_config = _SECTION

    command: list[str] = Field(default_factory=lambda: ["pytest", "-q", "-x", "--maxfail=20"])
    timeout_s: int = 180
    flaky_reruns: int = 3
    runner: str | None = None
    deps: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)


class AutofixSection(BaseModel):
    """MOD-00 §9 ``[autofix]``; MOD-09 adds ``llm_fixture``/``combine``."""

    model_config = _SECTION

    enabled: bool = True
    kinds: list[str] = Field(default_factory=lambda: list(DEFAULT_AUTOFIX_KINDS))
    max_lines: int = 50
    llm_fixture: bool = False
    combine: bool | None = None


class PushSection(BaseModel):
    """MOD-00 §9 ``[push]``; MOD-09 adds ``allow_actions_token``."""

    model_config = _SECTION

    mode: Literal["pr_branch_if_allowed", "stacked_pr", "never"] = "pr_branch_if_allowed"
    allow_actions_token: bool | None = None


class LabelsSection(BaseModel):
    """MOD-00 §9 ``[labels]``: subset-only against :data:`BUILTIN_LABELS`."""

    model_config = _SECTION

    allow: list[str] = Field(default_factory=lambda: list(BUILTIN_LABELS))


class BudgetSection(BaseModel):
    """MOD-00 §12 (MOD-01 row): ``[budget]`` overrides are lower-only."""

    model_config = _SECTION

    max_cost_usd: float | None = None
    max_wall_s: int | None = None
    max_steps: int | None = None
    max_tool_calls: int | None = None
    max_llm_calls: int | None = None
    max_tokens_in: int | None = None
    max_tokens_out: int | None = None
    max_sandbox_s: int | None = None
    max_comments: int | None = None
    max_pushes: int | None = None


class PolicySection(BaseModel):
    """MOD-10 P7: ``caps`` can only lower a per-tool cap; ``net_allow_remove`` removes."""

    model_config = _SECTION

    caps: dict[str, int] = Field(default_factory=dict)
    net_allow_remove: list[str] = Field(default_factory=list)


class TriggersSection(BaseModel):
    """MOD-04 §9.2 ``[triggers]``: size limits are lower-only, ``events`` subset-only."""

    model_config = _SECTION

    review_drafts: bool = False
    max_changed_lines: int = 2_000
    max_files: int = 100
    events: list[str] = Field(default_factory=lambda: list(BUILTIN_TRIGGER_EVENTS))


class ChatopsSection(BaseModel):
    """MOD-04 §9.2 ``[chatops]``; MOD-00 §12 REVIEW R14: ``author_may_stop`` is false."""

    model_config = _SECTION

    enabled: bool = True
    require_role: Literal["write", "maintain", "admin"] = "write"
    author_may_stop: bool = False
    approve_enabled: bool = True
    explain_cooldown_s: int = 600


class IssuesSection(BaseModel):
    """MOD-09 registers ``[issues] followup``."""

    model_config = _SECTION

    followup: bool | None = None


class GatherSection(BaseModel):
    """MOD-05 §9: the booleans may only disable; the two integers are lower-only."""

    model_config = _SECTION

    comments: bool = True
    commits: bool = True
    ci_logs: bool = True
    linked_issues: bool = True
    fetch_links: bool = True
    docs_in_diff: bool = True
    max_comments: int | None = None
    context_tokens: int | None = None


class NetSection(BaseModel):
    """MOD-05 §5.8: ``allow`` is a subset of :data:`NET_ALLOW`, never a superset."""

    model_config = _SECTION

    allow: list[str] = Field(default_factory=list)


class AnalyzersSection(BaseModel):
    """MOD-06 §12: ``max_parallel`` may not exceed three (LOW-RAM profile)."""

    model_config = _SECTION

    max_parallel: int | None = None


class DepsSection(BaseModel):
    """MOD-06 registers ``[deps]``; only the switch is modelled here."""

    model_config = _SECTION

    enabled: bool = True


class SecuritySection(BaseModel):
    """MOD-11/MOD-06 ``[security]``: allowlists are add-only, thresholds lower-only."""

    model_config = _SECTION

    secret_allow_paths: list[str] = Field(default_factory=list)
    fetch_allow: list[str] = Field(default_factory=list)
    link_allowlist: list[str] = Field(default_factory=list)
    agent_config_globs: list[str] = Field(default_factory=list)
    abstain_q: float | None = None
    min_confidence: float | None = None


class OncallSection(BaseModel):
    """MOD-19 (P2) registers ``[oncall]``."""

    model_config = _SECTION

    enabled: bool = False


class RepoConfig(BaseModel):
    """The ``.vigil.toml`` model (base sha only).

    Every section forbids unknown keys, which is why :func:`load_repo_config`
    validates one key at a time: a bad key keeps its default and is reported,
    instead of poisoning the rest of the file.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    review: ReviewSection = Field(default_factory=ReviewSection)
    paths: PathsSection = Field(default_factory=PathsSection)
    tests: TestsSection = Field(default_factory=TestsSection)
    autofix: AutofixSection = Field(default_factory=AutofixSection)
    push: PushSection = Field(default_factory=PushSection)
    labels: LabelsSection = Field(default_factory=LabelsSection)
    budget: BudgetSection = Field(default_factory=BudgetSection)
    policy: PolicySection = Field(default_factory=PolicySection)
    triggers: TriggersSection = Field(default_factory=TriggersSection)
    chatops: ChatopsSection = Field(default_factory=ChatopsSection)
    issues: IssuesSection = Field(default_factory=IssuesSection)
    gather: GatherSection = Field(default_factory=GatherSection)
    net: NetSection = Field(default_factory=NetSection)
    analyzers: AnalyzersSection = Field(default_factory=AnalyzersSection)
    deps: DepsSection = Field(default_factory=DepsSection)
    security: SecuritySection = Field(default_factory=SecuritySection)
    oncall: OncallSection = Field(default_factory=OncallSection)

    def effective_protected(self) -> list[str]:
        """The repo's accepted protected globs unioned with the built-in floor.

        The union is the whole point: a base config can add protected paths, never
        remove one (MOD-10 §5.4, "the floor cannot be shrunk").
        """
        return sorted(set(BUILTIN_PROTECTED) | set(self.paths.protected))


SECTIONS: dict[str, type[BaseModel]] = {
    "analyzers": AnalyzersSection,
    "autofix": AutofixSection,
    "budget": BudgetSection,
    "chatops": ChatopsSection,
    "deps": DepsSection,
    "gather": GatherSection,
    "issues": IssuesSection,
    "labels": LabelsSection,
    "net": NetSection,
    "oncall": OncallSection,
    "paths": PathsSection,
    "policy": PolicySection,
    "push": PushSection,
    "review": ReviewSection,
    "security": SecuritySection,
    "tests": TestsSection,
    "triggers": TriggersSection,
}

#: Lower-only overrides: ``(section, key) -> Settings attribute holding the ceiling``.
_LOWER_ONLY: dict[tuple[str, str], str] = {
    ("analyzers", "max_parallel"): "analyzers_max_parallel",
    ("budget", "max_comments"): "max_comments",
    ("budget", "max_cost_usd"): "budget_usd",
    ("budget", "max_llm_calls"): "max_llm_calls",
    ("budget", "max_pushes"): "max_pushes",
    ("budget", "max_sandbox_s"): "max_sandbox_s",
    ("budget", "max_steps"): "max_steps",
    ("budget", "max_tokens_in"): "max_tokens_in",
    ("budget", "max_tokens_out"): "max_tokens_out",
    ("budget", "max_tool_calls"): "max_tool_calls",
    ("budget", "max_wall_s"): "max_wall_s",
    ("gather", "context_tokens"): "gather_context_tokens_ceiling",
    ("gather", "max_comments"): "gather_max_comments_ceiling",
    ("security", "abstain_q"): "abstain_q_ceiling",
    ("triggers", "max_changed_lines"): "max_changed_lines",
    ("triggers", "max_files"): "max_files",
}

#: Ceilings that are blueprint constants rather than settings.
_CEILING_CONSTANTS: dict[str, float] = {
    "abstain_q_ceiling": ABSTAIN_Q_CEILING,
    "analyzers_max_parallel": ANALYZERS_MAX_PARALLEL_CEILING,
}

#: Subset-only allowlists: ``(section, key) -> the only members that survive``.
_SUBSET_ONLY: dict[tuple[str, str], tuple[str, ...]] = {
    ("labels", "allow"): BUILTIN_LABELS,
    ("net", "allow"): tuple(sorted(NET_ALLOW)),
    ("triggers", "events"): BUILTIN_TRIGGER_EVENTS,
}


def validate_protected_patterns(globs: Iterable[str]) -> tuple[list[str], list[str]]:
    """Split protected globs into ``(accepted, rejected)`` (MOD-10 §5.4).

    Rejected: negations (``!``), empty entries, entries longer than 200 chars,
    control characters, non-strings and patterns that do not compile. The reasons
    are short ASCII tokens; the offending pattern text is never echoed.
    """
    accepted: list[str] = []
    rejected: list[str] = []
    for raw in globs:
        if not isinstance(raw, str):
            rejected.append("not_a_string")
            continue
        pattern = raw.strip()
        if not pattern:
            rejected.append("empty")
            continue
        if pattern.startswith("!"):
            rejected.append("negation")
            continue
        if len(pattern) > 200:
            rejected.append("too_long")
            continue
        if any(ord(char) < 32 for char in pattern):
            rejected.append("control_char")
            continue
        try:
            pathspec.PathSpec.from_lines("gitignore", [pattern])
        except Exception:  # pathspec raises its own error types; any of them is a reject
            rejected.append("uncompilable")
            continue
        accepted.append(pattern)
    return accepted, rejected


class ConfigLoad(BaseModel):
    """The result of reading ``.vigil.toml`` (MOD-05 §4.3 ``ConfigLoad``).

    ``fail_closed=True`` means the file was unusable, so the effective config is
    defaults with autofix off and push never: review-only, and ``"config_invalid"``
    is in :attr:`reasons`.
    """

    model_config = ConfigDict(frozen=True)

    base_sha: str
    present: bool
    parse_ok: bool
    bytes: int
    config: RepoConfig
    digest: str
    overrides_rejected: list[str] = Field(default_factory=list)
    fail_closed: bool = False
    reasons: list[str] = Field(default_factory=list)
    sections: list[str] = Field(default_factory=list)

    @property
    def autofix_enabled(self) -> bool:
        return self.config.autofix.enabled and not self.fail_closed

    @property
    def push_mode(self) -> str:
        return "never" if self.fail_closed else self.config.push.mode


def _digest_of_config(cfg: RepoConfig) -> str:
    """``sha256(canon(cfg.model_dump(mode="json")))`` (MOD-05 §5.1)."""
    return digest_of(cfg.model_dump(mode="json"))


def _review_only_defaults() -> RepoConfig:
    """Defaults with the two escalation switches off (MOD-05 §5.1 fail closed)."""
    return RepoConfig(autofix=AutofixSection(enabled=False), push=PushSection(mode="never"))


def _line_col(exc: Exception, text: str) -> str:
    """``L:C`` out of a TOML error; ``?:?`` when the message has no position."""
    match = _TOML_POSITION.search(str(exc))
    if match is not None:
        return f"{match.group(1)}:{match.group(2)}"
    return "?:?"


def _expected(model: type[BaseModel], key: str) -> str:
    """A short type name for a rejected key's reason string."""
    text = str(model.model_fields[key].annotation)
    if "list" in text:
        return "list"
    if "dict" in text:
        return "table"
    if "bool" in text:
        return "bool"
    if "Literal" in text:
        return "enum"
    if "int" in text:
        return "int"
    if "float" in text:
        return "float"
    return "str"


def _validate_section(
    section: str,
    body: Mapping[str, Any],
    model: type[BaseModel],
    rejected: list[str],
) -> dict[str, Any]:
    """Keep the keys that type-check; reject the rest one at a time (MOD-05 §5.1)."""
    accepted: dict[str, Any] = {}
    for key, value in body.items():
        label = f"{_sanitize(section)}.{_sanitize(key)}"
        if key not in model.model_fields:
            rejected.append(_clip(f"{label}: unknown_key"))
            continue
        if isinstance(value, str) and len(value) > 200:
            rejected.append(_clip(f"{label}: too_long"))
            continue
        if isinstance(value, list) and len(value) > 100:
            rejected.append(_clip(f"{label}: too_many"))
            continue
        try:
            model.model_validate({key: value})
        except ValidationError:
            rejected.append(_clip(f"{label}: type:{_expected(model, key)}"))
            continue
        accepted[key] = value
    return accepted


def _ceiling(settings: Settings, source: str) -> float | None:
    """The operator ceiling a lower-only override is clamped to."""
    if source in _CEILING_CONSTANTS:
        return _CEILING_CONSTANTS[source]
    if source == "gather_max_comments_ceiling":
        return float(min(GATHER_MAX_COMMENTS_CEILING, settings.gather_max_comments))
    if source == "gather_context_tokens_ceiling":
        return float(min(GATHER_CONTEXT_TOKENS_CEILING, settings.gather_context_tokens))
    value = getattr(settings, source, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _apply_lower_only(cfg: RepoConfig, settings: Settings, rejected: list[str]) -> RepoConfig:
    """Clamp every lower-only override to its ceiling (MOD-00 §12, MOD-01 §9)."""
    replacements: dict[str, dict[str, Any]] = {}
    for (section_name, key), source in sorted(_LOWER_ONLY.items()):
        section = getattr(cfg, section_name)
        value = getattr(section, key)
        if value is None:
            continue
        ceiling = _ceiling(settings, source)
        if ceiling is None or value <= ceiling:
            continue
        rejected.append(_clip(f"{section_name}.{key}: not_lower"))
        replacement: int | float = float(ceiling) if isinstance(value, float) else int(ceiling)
        replacements.setdefault(section_name, {})[key] = replacement
    if replacements:
        # Every clamp for a section is applied in one copy, so two raises in the
        # same table cannot overwrite each other.
        cfg = cfg.model_copy(
            update={
                name: getattr(cfg, name).model_copy(update=fields) for name, fields in replacements.items()
            }
        )
    caps = cfg.policy.caps
    if caps:
        clamped: dict[str, int] = {}
        changed = False
        for tool, cap in caps.items():
            upper = settings.max_tool_calls
            if cap < 0 or cap > upper:
                rejected.append(_clip(f"policy.caps.{_sanitize(tool)}: not_lower"))
                clamped[tool] = min(max(cap, 0), upper)
                changed = True
            else:
                clamped[tool] = cap
        if changed:
            cfg = cfg.model_copy(update={"policy": cfg.policy.model_copy(update={"caps": clamped})})
    return cfg


def _apply_subset_only(cfg: RepoConfig, rejected: list[str]) -> RepoConfig:
    """Intersect allowlists with their built-in sets (MOD-05 §9, MOD-04 §9.2)."""
    updates: dict[str, Any] = {}
    for (section_name, key), allowed in sorted(_SUBSET_ONLY.items()):
        section = getattr(cfg, section_name)
        values = list(getattr(section, key))
        allowed_set = frozenset(allowed)
        kept = [item for item in values if item in allowed_set]
        dropped = len(values) - len(kept)
        if dropped:
            rejected.extend([_clip(f"{section_name}.{key}: not_allowed")] * dropped)
            updates[section_name] = section.model_copy(update={key: kept})
    if updates:
        cfg = cfg.model_copy(update=updates)
    return cfg


def _fail_closed(base_sha: str, reason: str, nbytes: int) -> ConfigLoad:
    """Defaults, autofix off, push never, reason ``config_invalid`` (MOD-05 §5.1)."""
    cfg = _review_only_defaults()
    return ConfigLoad(
        base_sha=base_sha,
        present=True,
        parse_ok=False,
        bytes=nbytes,
        config=cfg,
        digest=_digest_of_config(cfg),
        overrides_rejected=[_clip(reason)],
        fail_closed=True,
        reasons=["config_invalid"],
        sections=[],
    )


def load_repo_config(
    raw: bytes | None,
    base_sha: str,
    *,
    settings: Settings | None = None,
) -> ConfigLoad:
    """Read ``.vigil.toml`` bytes into a :class:`ConfigLoad` (MOD-05 §5.1).

    ``raw=None`` (the file is absent at the base sha) yields the defaults with
    ``present=False``. An oversized, non-UTF-8 or unparsable file yields the
    fail-closed result -- never an exception. Unknown sections and keys, an attempt
    to raise a lower-only cap and an attempt to drop a protected floor entry are
    all reported in ``overrides_rejected`` while the safe value stays in force, so
    nothing in an untrusted file can widen a limit.

    ``settings`` supplies the operator ceilings for the lower-only checks; the
    MOD-00 defaults are used when it is omitted, which keeps this function a pure
    function of its arguments.
    """
    active = settings if settings is not None else Settings()
    if raw is None:
        cfg = RepoConfig()
        return ConfigLoad(
            base_sha=base_sha,
            present=False,
            parse_ok=True,
            bytes=0,
            config=cfg,
            digest=_digest_of_config(cfg),
            overrides_rejected=[],
            fail_closed=False,
            reasons=[],
            sections=[],
        )
    nbytes = len(raw)
    if nbytes > CONFIG_BYTES_MAX:
        return _fail_closed(base_sha, "file: file_too_large", nbytes)
    body = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return _fail_closed(base_sha, "file: invalid_utf8", nbytes)
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return _fail_closed(base_sha, f"file: parse_error@{_line_col(exc, text)}", nbytes)
    rejected: list[str] = []
    accepted: dict[str, Any] = {}
    for name, section_body in document.items():
        model = SECTIONS.get(name)
        if model is None:
            rejected.append(_clip(f"{_sanitize(name)}: unknown_section"))
            continue
        if not isinstance(section_body, dict):
            rejected.append(_clip(f"{_sanitize(name)}: type:table"))
            continue
        accepted[name] = _validate_section(name, section_body, model, rejected)
    cfg = RepoConfig.model_validate(accepted)
    cfg = _apply_lower_only(cfg, active, rejected)
    cfg = _apply_subset_only(cfg, rejected)
    good_patterns, bad_patterns = validate_protected_patterns(cfg.paths.protected)
    rejected.extend(_clip(f"paths.protected: {reason}") for reason in bad_patterns)
    cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"protected": good_patterns})})
    return ConfigLoad(
        base_sha=base_sha,
        present=True,
        parse_ok=True,
        bytes=nbytes,
        config=cfg,
        digest=_digest_of_config(cfg),
        overrides_rejected=rejected[:50],
        fail_closed=False,
        reasons=[],
        sections=sorted(accepted),
    )
