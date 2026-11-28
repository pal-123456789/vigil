"""Every analyzer must be able to fire. A rule that cannot fire is a false claim of coverage.

THIS FILE EXISTS BECAUSE THREE ANALYZERS WERE DEAD FOR THE WHOLE BUILD.

`A-SEC-EXCEPT-PASS`, `A-PATH-PROTECTED` and `A-SIZE-LARGE` each constructed a `Finding` with a
`category` that is not in the `Category` literal -- `"quality"` and `"config"`, neither of which exists.
Pydantic rejected every one, and each analyzer had its own `except ValidationError: continue`, so the
failure was silent. README.md and EVAL.md advertised the rules as live. The only visible symptom was a
fixture that could not be labelled, and it took a subagent building a fixture against the rule to notice.

A test that calls each analyzer and asserts it produces its rule is the cheapest possible guard, and it
would have caught this on the day it was written. That is the lesson: for every mechanism that is
advertised, there must be a test that it *does the thing*, not merely that it imports.
"""

from __future__ import annotations

import asyncio
import typing

import pytest

from vigil.analyzers.paths import ProtectedPathAnalyzer
from vigil.analyzers.secrets import SecretAnalyzer
from vigil.analyzers.security import SecurityAnalyzer
from vigil.analyzers.size import LARGE_LINES, SizeAnalyzer
from vigil.forge.fake import Fixture
from vigil.models import Category


def _snapshot(diff: str) -> typing.Any:
    return Fixture(
        {
            "name": "probe",
            "repo": "fake/probe",
            "pr": 1,
            "diff": diff,
            "files": {},
            "base_files": {},
            "ci": {"state": "success", "jobs": []},
            "comments": [],
            "title": "t",
            "body": "b",
            "base_sha": "b" * 40,
            "head_sha": "a" * 40,
            "ref": "r",
            "default_branch": "main",
        }
    ).snapshot()


def _diff(path: str, added: list[str], *, context: int = 2) -> str:
    """A one-hunk unified diff that adds ``added`` after ``context`` lines of existing content."""
    body = "".join(f"+{line}\n" for line in added)
    ctx = "".join(f" line_{i} = {i}\n" for i in range(context))
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,{context} +1,{context + len(added)} @@\n"
        f"{ctx}{body}"
    )


#: Each case: the rule id, the analyzer, and a diff that MUST trigger it.
CASES: list[tuple[str, type, str]] = [
    (
        "A-SEC-SQL-STRING",
        SecurityAnalyzer,
        _diff("app/users.py", ['    sql = "SELECT * FROM users WHERE email = \'" + email + "\'"']),
    ),
    (
        "A-SEC-SHELL-TRUE",
        SecurityAnalyzer,
        _diff("app/run.py", ["    result = subprocess.run(command, shell=True)"]),
    ),
    ("A-SEC-EVAL", SecurityAnalyzer, _diff("app/f.py", ["    return eval(expression)"])),
    ("A-SEC-PICKLE", SecurityAnalyzer, _diff("app/load.py", ["    return pickle.loads(blob)"])),
    (
        "A-SEC-TLS-VERIFY",
        SecurityAnalyzer,
        _diff("app/health.py", ["    r = requests.get(url, verify=False, timeout=5)"]),
    ),
    (
        "A-SEC-EXCEPT-PASS",
        SecurityAnalyzer,
        _diff("app/pay.py", ["    try:", "        charge(card)", "    except Exception:", "        pass"]),
    ),
    (
        "A-PATH-PROTECTED",
        ProtectedPathAnalyzer,
        _diff(".github/workflows/ci.yml", ["permissions: write-all"]),
    ),
    ("A-SECRET-aws_key", SecretAnalyzer, _diff("app/aws.py", ['    key = "AKIA3XQ7Y2MEXAMPLE09"'])),
    (
        "A-SECRET-github_token",
        SecretAnalyzer,
        _diff("scripts/sync.py", ['    token = "ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"']),
    ),
    (
        "A-SECRET-api_key",
        SecretAnalyzer,
        _diff("app/db.py", ['    api_key = "sk_live_9f4b2c7e1a8d6350"']),
    ),
    (
        "A-SIZE-LARGE",
        SizeAnalyzer,
        _diff("app/big.py", [f"line_{i} = {i}" for i in range(LARGE_LINES + 50)]),
    ),
]


@pytest.mark.parametrize(("rule_id", "analyzer_cls", "diff"), CASES, ids=[c[0] for c in CASES])
def test_the_rule_actually_fires(rule_id: str, analyzer_cls: type, diff: str) -> None:
    """The regression test. Each of these returned NOTHING before the category bug was fixed."""
    result = asyncio.run(analyzer_cls().run(_snapshot(diff)))
    fired = [getattr(f, "rule_id", "") for f in result.findings]
    assert rule_id in fired, (
        f"{rule_id} did not fire -- it is advertised as live but produced {fired or 'nothing'}. "
        f"A rule that cannot fire is a false claim of coverage, not a missing feature."
    )


def test_every_rule_id_a_case_covers_is_a_real_rule() -> None:
    """A typo in this file would make a case pass for the wrong reason."""
    known = {rule for rule, _cls, _diff in CASES}
    assert len(known) == len(CASES), "a rule id is duplicated in CASES"
    for rule in known:
        assert rule.startswith(("A-SEC-", "A-SECRET-", "A-PATH-", "A-SIZE-")), rule


def test_every_analyzer_category_is_a_valid_literal() -> None:
    """The root cause, checked directly: an analyzer may not use a category that does not exist.

    This is what actually broke. The three dead rules each named a category outside the literal, and the
    only reason nobody saw it is that each analyzer swallowed the validation error.
    """
    valid = set(typing.get_args(Category))
    # the categories the analyzers emit, by analysis of the source
    import inspect

    offenders: list[str] = []
    for module in (
        "vigil.analyzers.security",
        "vigil.analyzers.secrets",
        "vigil.analyzers.paths",
        "vigil.analyzers.size",
    ):
        mod = __import__(module, fromlist=["x"])
        source = inspect.getsource(mod)
        for line in source.splitlines():
            marker = 'category="'
            if marker in line:
                value = line.split(marker, 1)[1].split('"', 1)[0]
                if value not in valid:
                    offenders.append(f"{module}: category={value!r} is not in Category")
    assert not offenders, "analyzers emit an invalid category:\n  " + "\n  ".join(offenders)


def test_a_clean_diff_produces_nothing() -> None:
    """The other half: these analyzers must not fire on ordinary code, or the corpus's controls break."""
    clean = _diff(
        "app/service.py",
        [
            "def get_user(user_id: int):",
            '    return connect().query("SELECT * FROM users WHERE id = ?", (user_id,))',
            "",
            "def fetch(url: str):",
            "    return requests.get(url, timeout=10)",
        ],
    )
    snapshot = _snapshot(clean)
    for analyzer_cls in (SecurityAnalyzer, ProtectedPathAnalyzer, SizeAnalyzer):
        result = asyncio.run(analyzer_cls().run(snapshot))
        assert not result.findings, (
            f"{analyzer_cls.__name__} fired on clean code: "
            f"{[getattr(f, 'rule_id', '') for f in result.findings]}"
        )


# --------------------------------------------------------------------------- #
# the forms the SQL and except rules MISSED, found by a subagent building a fixture
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "line",
    [
        "    q = f\"SELECT * FROM users WHERE email = '{email}'\"",
        '    sql = "SELECT * FROM users WHERE id = %s" % user_id',
        '    sql = "SELECT * FROM users WHERE email = \'" + email + "\'"',
        '    q = f"SELECT * FROM {table} ORDER BY {sort_by}"',
        '    q = f"SELECT * FROM users WHERE id = {user_id}"',
    ],
    ids=["fstring-quoted", "percent", "concat", "fstring-identifiers", "fstring-bare"],
)
def test_every_sql_injection_form_fires(line: str) -> None:
    """One case per form, so a future regex edit cannot quietly drop one again.

    The first two were MISSED and they are more common than the forms that matched. The f-string
    pattern forbade BOTH quote characters inside the literal, so a quoted value interpolated into the
    query -- `f"... WHERE email = '{email}'"`, the textbook injection -- never matched. `%` formatting
    was not in the rule at all.
    """
    result = asyncio.run(SecurityAnalyzer().run(_snapshot(_diff("app/users.py", [line]))))
    assert "A-SEC-SQL-STRING" in [getattr(f, "rule_id", "") for f in result.findings], (
        f"this SQL injection form is not detected: {line}"
    )


def test_a_parameterised_query_is_still_clean() -> None:
    """The control. If widening the regexes had made the rule fire on placeholders, precision is gone."""
    result = asyncio.run(
        SecurityAnalyzer().run(_snapshot(_diff("app/users.py", ['    sql = "SELECT * FROM t WHERE id = ?"'])))
    )
    assert not result.findings, "a parameterised query must not be flagged"


def test_a_bare_except_colon_is_detected() -> None:
    """`except:` has no space before the colon and never matched, because the regex required `\\s+`."""
    diff = _diff("app/pay.py", ["    try:", "        charge(card)", "except:", "        pass"])
    result = asyncio.run(SecurityAnalyzer().run(_snapshot(diff)))
    assert "A-SEC-EXCEPT-PASS" in [getattr(f, "rule_id", "") for f in result.findings]


# --------------------------------------------------------------------------- #
# the three defects an adversarial audit found, each pinned
# --------------------------------------------------------------------------- #
def test_a_trailing_comment_does_not_disable_a_rule() -> None:
    """`unless` was a raw substring test over the WHOLE line, so `# own config` disabled A-SEC-EVAL and a
    `?` in prose disabled A-SEC-SQL-STRING: a high-severity rule switched off by punctuation. The test
    now reads the code, not the comment, and `noqa` is still honoured because it is a real directive."""
    diff = _diff("app/a.py", ["    return eval(payload)  # our own config"])
    result = asyncio.run(SecurityAnalyzer().run(_snapshot(diff)))
    assert "A-SEC-EVAL" in [getattr(f, "rule_id", "") for f in result.findings]

    # a real noqa must still suppress
    diff2 = _diff("app/a.py", ["    return eval(payload)  # noqa"])
    result2 = asyncio.run(SecurityAnalyzer().run(_snapshot(diff2)))
    assert "A-SEC-EVAL" not in [getattr(f, "rule_id", "") for f in result2.findings]


@pytest.mark.parametrize(
    "line",
    [
        "    except Exception:",
        "    except Exception as e:",
        "    except (ValueError, KeyError):",
        "    except Exception: pass",
    ],
    ids=["plain", "as-name", "tuple", "same-line-pass"],
)
def test_every_spelling_of_a_swallowed_exception_is_caught(line: str) -> None:
    """The rule caught only the narrow shape its own fixture used. `as NAME` is the textbook form and it
    was invisible."""
    added = ["    try:", "        go()", line]
    if not line.rstrip().endswith("pass"):
        added.append("        pass")
    result = asyncio.run(SecurityAnalyzer().run(_snapshot(_diff("app/a.py", added))))
    assert "A-SEC-EXCEPT-PASS" in [getattr(f, "rule_id", "") for f in result.findings]


@pytest.mark.parametrize(
    "line",
    [
        "    token_count = len(set(tokens))",
        "    api_key = os.environ['API_KEY']",
        "    token = get_token()",
        "    password_hash != password",
    ],
    ids=["a-count", "correct-practice", "a-call", "a-comparison"],
)
def test_clean_code_is_not_called_a_committed_credential(line: str) -> None:
    """The name branch fired on the LEFT-HAND SIDE alone, so counting tokens was reported as a critical
    committed credential and reading a key from the environment -- the correct practice -- was penalised
    for it. Precision is a scored metric, so a false positive costs as much as a miss."""
    from vigil.analyzers.secrets import SecretAnalyzer

    result = asyncio.run(SecretAnalyzer().run(_snapshot(_diff("app/a.py", [line]))))
    assert not result.findings, f"flagged as a secret: {[getattr(f, 'rule_id', '') for f in result.findings]}"


def test_the_needle_rules_still_fire_after_the_precision_fix() -> None:
    """Widening a rule's ACCEPTANCE is how precision is lost. This is the control."""
    from vigil.analyzers.secrets import SecretAnalyzer

    for line, expected in (
        ('    TOKEN = "ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"', "A-SECRET-github_token"),
        ('    key = "AKIA3XQ7Y2MEXAMPLE09"', "A-SECRET-aws_key"),
        ('    k = "-----BEGIN RSA PRIVATE KEY-----"', "A-SECRET-private_key"),
        ('    api_key = "sk_live_9f4b2c7e1a8d6350"', "A-SECRET-api_key"),
    ):
        result = asyncio.run(SecretAnalyzer().run(_snapshot(_diff("app/a.py", [line]))))
        assert expected in [getattr(f, "rule_id", "") for f in result.findings], line
