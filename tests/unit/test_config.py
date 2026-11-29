"""Unit tests for :mod:`vigil.config`.

Contracts under test: MOD-00 §9 (the environment surface and the ``.vigil.toml``
defaults), MOD-00 §12 (AUDIT C22's own env loader, REVIEW R04's lower-only
thresholds, D5/D5b's Adaption key and key file), MOD-05 §5.1 (per-key rejection
and the fail-closed result) and MOD-10 §5.4 (the protected-path floor).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import SecretStr

import vigil.config as config_module
from vigil.config import (
    BUILTIN_LABELS,
    BUILTIN_PROTECTED,
    BUILTIN_TRIGGER_EVENTS,
    NET_ALLOW,
    ConfigLoad,
    RepoConfig,
    Settings,
    load_adaption_key,
    load_repo_config,
    load_settings,
    read_env_file,
    resolve_adaption_key,
    validate_protected_patterns,
)
from vigil.errors import ConfigError

SOURCE_TEXT = Path(config_module.__file__).read_text(encoding="utf-8")
SOURCE_LOWER = SOURCE_TEXT.lower()
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# A realistic base-sha file: every section the register knows about.
FULL_CONFIG = b"""
[review]
languages = ["python"]
max_comments = 5
min_severity_inline = "high"

[paths]
ignore = ["**/vendor/**"]

[tests]
command = ["pytest", "-q"]
timeout_s = 60

[autofix]
enabled = false
kinds = ["format"]

[push]
mode = "never"

[labels]
allow = ["size/S"]

[budget]
max_cost_usd = 0.25

[gather]
ci_logs = false

[net]
allow = ["api.github.com"]

[triggers]
max_files = 20

[chatops]
author_may_stop = false
"""


# --------------------------------------------------------------------------- #
# Settings defaults and the environment loader                                #
# --------------------------------------------------------------------------- #
def test_config_01_defaults_match_mod00_section_9() -> None:
    settings = Settings()
    assert settings.mode == "replay"
    assert settings.forge == "fake"
    assert settings.home == Path.home() / ".vigil"
    assert settings.trace_dir == Path("traces")
    assert settings.docker_image == "vigil/sandbox-py:0.1"
    assert settings.sandbox_cpus == 2
    assert settings.max_concurrent_runs == 1
    assert settings.monitor_port == 8700
    assert settings.fixed_clock is False
    assert settings.sandbox == "auto"
    assert settings.log_level == "INFO"
    assert settings.github_token is None
    assert settings.adaption_api_key is None
    assert settings.model_analyze and settings.model_fast and settings.model_deep
    assert settings.adaption_base_url.startswith("https://")
    # An empty environment is exactly the defaults, and no .env is consulted.
    assert load_settings(env={}) == Settings()


def test_config_02_environment_overrides_are_read_and_typed() -> None:
    settings = load_settings(
        env={
            "VIGIL_MODE": "live",
            "VIGIL_FORGE": "github",
            "VIGIL_FIXED_CLOCK": "1",
            "VIGIL_MAX_CONCURRENT_RUNS": "2",
            "VIGIL_ALLOWED_REPOS": "o/a, o/b",
            "VIGIL_SANDBOX_MEMORY": "512m",
            "ADAPTION_API_KEY": "pt_live_TTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTT",
            "ADAPTION_BASE_URL": "https://example.invalid/api/v1",
            "PATH": "/usr/bin",
            "SOMETHING_ELSE": "ignored",
        }
    )
    assert settings.mode == "live"
    assert settings.forge == "github"
    assert settings.fixed_clock is True
    assert settings.max_concurrent_runs == 2
    assert settings.allowed_repos == ("o/a", "o/b")
    assert settings.sandbox_memory == "512m"
    assert isinstance(settings.adaption_api_key, SecretStr)
    assert settings.adaption_base_url == "https://example.invalid/api/v1"


def test_config_03_dotenv_is_parsed_and_never_overrides_real_env(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# a comment\n"
        "\n"
        "VIGIL_MODE=live\n"
        "GITHUB_TOKEN=token-from-file\n"
        'export VIGIL_DOCKER_IMAGE="vigil/other:2"\n'
        "VIGIL_SANDBOX_CPUS=1\n"
        "not a key value line\n",
        encoding="utf-8",
    )
    parsed = read_env_file(dotenv)
    assert parsed["VIGIL_MODE"] == "live"
    assert parsed["VIGIL_DOCKER_IMAGE"] == "vigil/other:2"
    assert "not a key value line" not in " ".join(parsed)
    assert set(parsed) == {
        "VIGIL_MODE",
        "GITHUB_TOKEN",
        "VIGIL_DOCKER_IMAGE",
        "VIGIL_SANDBOX_CPUS",
    }
    settings = load_settings(env={"VIGIL_MODE": "offline"}, dotenv_path=dotenv)
    assert settings.mode == "offline"  # the real environment wins
    assert settings.docker_image == "vigil/other:2"  # quotes stripped
    assert settings.sandbox_cpus == 1
    assert settings.github_token is not None
    assert settings.github_token.get_secret_value() == "token-from-file"
    # A missing file is not an error, and no file is read without being asked for.
    assert read_env_file(tmp_path / "absent.env") == {}
    assert load_settings(env={"VIGIL_MODE": "replay"}).mode == "replay"


def test_config_04_budget_floats_have_the_registered_defaults() -> None:
    settings = Settings()
    assert isinstance(settings.budget_usd, float)
    assert isinstance(settings.daily_budget_usd, float)
    assert settings.budget_usd == 0.50
    assert settings.daily_budget_usd == 5.00
    overridden = load_settings(env={"VIGIL_BUDGET_USD": "0.75", "VIGIL_DAILY_BUDGET_USD": "12"})
    assert overridden.budget_usd == 0.75
    assert overridden.daily_budget_usd == 12.0
    assert isinstance(overridden.daily_budget_usd, float)


def test_config_05_adaption_key_is_a_secret_everywhere() -> None:
    raw = "pt_live_SSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSS"
    settings = Settings(adaption_api_key=raw)
    assert isinstance(settings.adaption_api_key, SecretStr)
    assert settings.adaption_key_present is True
    assert raw not in str(settings.adaption_api_key)
    assert raw not in repr(settings.adaption_api_key)
    assert raw not in repr(settings)
    assert raw not in str(settings.public_summary())
    assert raw not in str(settings.model_dump())
    assert raw not in str(settings.model_dump(mode="json"))
    assert settings.public_summary()["adaption_key_present"] is True


def test_config_06_no_forbidden_vendor_name_in_the_module_source() -> None:
    # `grep -c -i anthropic src/vigil/config.py` must be 0: the live provider is
    # Adaption, and no vendored key name may appear in this module.
    assert SOURCE_LOWER.count("anthropic") == 0
    assert len(SOURCE_TEXT) > 0


def test_config_07_adaption_key_file_helper_is_private_and_quiet(tmp_path: Path) -> None:
    key_file = tmp_path / "adaption.key"
    key_file.write_text("pt_live_FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF\n", encoding="utf-8")
    key_file.chmod(0o600)
    secret = load_adaption_key(key_file)
    assert secret is not None
    assert secret.get_secret_value() == "pt_live_FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF"
    assert "pt_live_FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF" not in repr(secret)
    # Anything group- or world-accessible is refused rather than trusted.
    key_file.chmod(0o644)
    assert load_adaption_key(key_file) is None
    key_file.chmod(0o600)
    assert load_adaption_key(tmp_path / "missing.key") is None
    assert load_adaption_key(tmp_path) is None  # a directory is not a key file
    env_settings = Settings(adaption_api_key="from-env")
    resolved = resolve_adaption_key(env_settings, key_file)
    assert resolved is not None
    assert resolved.get_secret_value() == "from-env"  # the environment wins


def test_config_08_key_file_is_only_read_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key_file = tmp_path / "adaption.key"
    key_file.write_text("pt_live_LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLL", encoding="utf-8")
    key_file.chmod(0o600)
    calls: list[str] = []

    def _record() -> Path:
        calls.append("read")
        return key_file

    monkeypatch.setattr(config_module, "adaption_key_path", _record)
    Settings()
    load_settings(env={})
    assert calls == []  # building Settings never touches the key file
    resolved = resolve_adaption_key(Settings())
    assert resolved is not None
    assert resolved.get_secret_value() == "pt_live_LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLL"
    assert calls == ["read"]


def test_config_09_settings_errors_name_the_field_and_never_the_value() -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_settings(
            env={
                "VIGIL_MONITOR_PORT": "not-a-number",
                "ADAPTION_API_KEY": "pt_live_DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD",
            }
        )
    message = str(excinfo.value)
    assert "monitor_port" in message.lower()
    assert "pt_live_DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD" not in message


def test_config_10_env_may_only_lower_the_anomaly_threshold() -> None:
    assert Settings().max_denials == 8
    assert load_settings(env={"VIGIL_MAX_DENIALS": "20"}).max_denials == 8
    assert load_settings(env={"VIGIL_MAX_DENIALS": "3"}).max_denials == 3


def test_config_11_concurrent_run_cap_takes_the_stricter_reading() -> None:
    settings = Settings()
    assert settings.max_concurrent_runs == 1
    assert settings.max_runs == 2
    assert settings.effective_max_concurrent_runs == 1


# --------------------------------------------------------------------------- #
# RepoConfig: the base-sha .vigil.toml                                        #
# --------------------------------------------------------------------------- #
def test_config_12_absent_config_is_defaults_not_failure() -> None:
    loaded = load_repo_config(None, "base-sha")
    assert isinstance(loaded, ConfigLoad)
    assert loaded.present is False
    assert loaded.parse_ok is True
    assert loaded.fail_closed is False
    assert loaded.bytes == 0
    assert loaded.config == RepoConfig()
    assert loaded.reasons == []
    assert HEX64_RE.match(loaded.digest) is not None


def test_config_13_full_config_is_parsed_section_by_section() -> None:
    loaded = load_repo_config(FULL_CONFIG, "base-sha")
    assert loaded.present is True
    assert loaded.parse_ok is True
    assert loaded.fail_closed is False
    assert loaded.overrides_rejected == []
    assert loaded.config.review.max_comments == 5
    assert loaded.config.review.min_severity_inline == "high"
    assert loaded.config.tests.command == ["pytest", "-q"]
    assert loaded.config.tests.timeout_s == 60
    assert loaded.config.autofix.enabled is False
    assert loaded.config.autofix.kinds == ["format"]
    assert loaded.config.push.mode == "never"
    assert loaded.config.labels.allow == ["size/S"]
    assert loaded.config.budget.max_cost_usd == 0.25
    assert loaded.config.gather.ci_logs is False
    assert loaded.config.net.allow == ["api.github.com"]
    assert loaded.config.triggers.max_files == 20
    assert "review" in loaded.sections and "budget" in loaded.sections
    assert loaded.autofix_enabled is False
    assert loaded.push_mode == "never"


def test_config_14_fail_closed_on_invalid_toml_and_bad_bytes() -> None:
    broken = load_repo_config(b"[[review]\nmax_comments = 3\n", "base-sha")
    assert broken.fail_closed is True
    assert broken.parse_ok is False
    assert broken.config.autofix.enabled is False
    assert broken.config.push.mode == "never"
    assert broken.autofix_enabled is False
    assert broken.push_mode == "never"
    assert broken.reasons == ["config_invalid"]
    assert broken.overrides_rejected[0].startswith("file: parse_error@")
    assert broken.config.effective_protected() == RepoConfig().effective_protected()

    utf8 = load_repo_config(b"\xff\xfe\x00\x00not utf-8", "base-sha")
    assert utf8.fail_closed is True
    assert utf8.parse_ok is False
    assert utf8.overrides_rejected == ["file: invalid_utf8"]

    huge = load_repo_config(b"x" * 70_000, "base-sha")
    assert huge.fail_closed is True
    assert huge.overrides_rejected == ["file: file_too_large"]


def test_config_15_unknown_section_and_key_are_rejected_but_safe() -> None:
    loaded = load_repo_config(
        b"[review]\nmax_commentz = 1\nmax_comments = 5\n[nonsense]\nx = 1\n",
        "base-sha",
    )
    assert loaded.fail_closed is False
    assert loaded.parse_ok is True
    assert "review.max_commentz: unknown_key" in loaded.overrides_rejected
    assert "nonsense: unknown_section" in loaded.overrides_rejected
    # The good key still applies and the unknown one cannot invent a value.
    assert loaded.config.review.max_comments == 5
    assert loaded.sections == ["review"]
    # A wrongly typed key is rejected too, keeping the default.
    typed = load_repo_config(b'[review]\nmax_comments = "many"\n', "base-sha")
    assert "review.max_comments: type:int" in typed.overrides_rejected
    assert typed.config.review.max_comments == 12


def test_config_16_budget_cap_raise_is_refused_lower_only() -> None:
    ceiling = Settings()
    loaded = load_repo_config(
        b"[budget]\nmax_cost_usd = 99.0\nmax_wall_s = 100000\nmax_steps = 5\n",
        "base-sha",
        settings=ceiling,
    )
    assert loaded.fail_closed is False
    assert "budget.max_cost_usd: not_lower" in loaded.overrides_rejected
    assert "budget.max_wall_s: not_lower" in loaded.overrides_rejected
    # The attempt is not in force: the effective cap is the operator ceiling.
    assert loaded.config.budget.max_cost_usd == ceiling.budget_usd == 0.50
    assert loaded.config.budget.max_wall_s == ceiling.max_wall_s == 600
    assert loaded.config.budget.max_steps == 5  # lowering is allowed
    lowered = load_repo_config(b"[budget]\nmax_cost_usd = 0.25\n", "base-sha", settings=ceiling)
    assert lowered.config.budget.max_cost_usd == 0.25
    assert lowered.overrides_rejected == []
    # With a higher operator ceiling, the repo's value is admitted.
    generous = Settings(budget_usd=2.0)
    allowed = load_repo_config(b"[budget]\nmax_cost_usd = 1.5\n", "base-sha", settings=generous)
    assert allowed.config.budget.max_cost_usd == 1.5
    # ... but it still cannot exceed the run-wide tool cap through [policy] caps.
    caps = load_repo_config(
        b"[policy]\n[policy.caps]\nrun_tests = 9999\n",
        "base-sha",
        settings=ceiling,
    )
    assert any(reason.startswith("policy.caps.run_tests: not_lower") for reason in caps.overrides_rejected)
    assert caps.config.policy.caps["run_tests"] == ceiling.max_tool_calls


def test_config_17_protected_floor_cannot_shrink() -> None:
    loaded = load_repo_config(
        b'[paths]\nprotected = ["!**/auth/**", "", "docs/**", "' + b"x" * 300 + b'"]\n',
        "base-sha",
    )
    assert loaded.fail_closed is False
    reasons = " | ".join(loaded.overrides_rejected)
    assert "paths.protected: negation" in reasons
    assert "paths.protected: empty" in reasons
    assert "paths.protected: too_long" in reasons
    # Only the acceptable addition survives, and the built-in floor is intact.
    assert loaded.config.paths.protected == ["docs/**"]
    effective = set(loaded.config.effective_protected())
    assert set(BUILTIN_PROTECTED) <= effective
    assert {"**/auth/**", "**/*.pem", ".github/**"} <= effective
    assert "docs/**" in effective
    # Even an empty list cannot remove the floor.
    empty = load_repo_config(b"[paths]\nprotected = []\n", "base-sha")
    assert set(BUILTIN_PROTECTED) <= set(empty.config.effective_protected())


def test_config_18_allowlists_are_subset_only() -> None:
    loaded = load_repo_config(
        b'[net]\nallow = ["api.github.com", "evil.example.com"]\n'
        b'[labels]\nallow = ["size/S", "vigil:god-mode"]\n'
        b'[triggers]\nevents = ["opened", "deleted"]\n',
        "base-sha",
    )
    assert loaded.config.net.allow == ["api.github.com"]
    assert loaded.config.labels.allow == ["size/S"]
    assert loaded.config.triggers.events == ["opened"]
    assert loaded.overrides_rejected.count("net.allow: not_allowed") == 1
    assert loaded.overrides_rejected.count("labels.allow: not_allowed") == 1
    assert loaded.overrides_rejected.count("triggers.events: not_allowed") == 1
    assert set(loaded.config.net.allow) <= NET_ALLOW
    assert set(loaded.config.labels.allow) <= set(BUILTIN_LABELS)
    assert set(loaded.config.triggers.events) <= set(BUILTIN_TRIGGER_EVENTS)


def test_config_19_digest_is_stable_and_content_addressed() -> None:
    first = load_repo_config(FULL_CONFIG, "base-sha")
    second = load_repo_config(FULL_CONFIG, "base-sha")
    assert HEX64_RE.match(first.digest) is not None
    assert first.digest == second.digest
    other = load_repo_config(FULL_CONFIG.replace(b"max_comments = 5", b"max_comments = 6"), "base-sha")
    assert other.digest != first.digest
    assert first.base_sha == "base-sha"


def test_config_20_protected_pattern_helper_rejects_the_floor_breakers() -> None:
    accepted, rejected = validate_protected_patterns(["src/**", "!src/**", "", "y" * 201, "a\x00b"])
    assert accepted == ["src/**"]
    assert rejected == ["negation", "empty", "too_long", "control_char"]
    good, bad = validate_protected_patterns(list(BUILTIN_PROTECTED))
    assert bad == []
    assert len(good) == len(BUILTIN_PROTECTED)


def test_config_21_review_only_shape_is_the_safe_default() -> None:
    loaded = load_repo_config(b"[[review]\n", "base-sha")
    assert loaded.config.autofix.enabled is False
    assert loaded.config.autofix.max_lines == 50  # the rest of the defaults survive
    assert loaded.overrides_rejected
    assert loaded.autofix_enabled is False
    assert loaded.push_mode == "never"
    # A healthy config keeps the optimistic defaults.
    healthy = load_repo_config(None, "base-sha")
    assert healthy.config.autofix.enabled is True
    assert healthy.push_mode == "pr_branch_if_allowed"
