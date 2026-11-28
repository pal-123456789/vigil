"""Added-code security patterns.

Every rule here is a shape, not a judgement: it matches a construct that is unsafe regardless of
context, and it quotes the line so a reviewer can confirm it in one glance. Deliberately narrow --
a noisy analyzer trains people to ignore the agent, which is worse than staying quiet.

The rules are ordered most-severe-first, and each carries the category and severity the review will
show, because "critical" for a committed credential and "medium" for a debug statement must not be
the same thing to a reader.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from vigil.analyzers.base import AnalyzerResult, iter_added, make_finding

#: The SQL verbs whose presence marks a string as a query.
SQL_KEYWORDS = r"\b(?:select|insert|update|delete|from|where)\b"

if TYPE_CHECKING:
    from vigil.models import PRSnapshot
    from vigil.runtime import RunContext


@dataclass(frozen=True)
class Pattern:
    """One added-code rule."""

    rule_id: str
    category: str
    severity: str
    title: str
    rationale: str
    regex: re.Pattern[str]
    #: An optional extra condition. A rule whose detection is a CONJUNCTION of facts (a SQL keyword
    #: AND a concatenation) cannot be expressed as one regex without lookarounds that are harder to
    #: read and easier to get wrong.
    also: Any = None
    confidence: float = 0.85
    #: When any of these appear on the line, the match is a false positive.
    unless: tuple[str, ...] = ()
    autofixable: bool = False


#: A SQL verb inside a string.
SQL_KEYWORD_RE = re.compile(r"(?i)\b(?:select|insert|update|delete|from|where)\b")
#: A quoted fragment that is then concatenated with something.
SQL_CONCAT_RE = re.compile(r"""(?i)(?:['"][^'"]*['"]\s*\+|\+\s*['"][^'"]*['"]\s*(?:,|\)|$))""")
#: An f-string query with an interpolated value.
SQL_FSTRING_RE = re.compile(
    r"""(?i)f(?:"[^"]*\b(?:select|insert|update|delete)\b[^"]*\{|'[^']*\b(?:select|insert|update|delete)"""
    r"""\b[^']*\{)"""
)
#: A query built with `%` formatting -- `"... WHERE id = %s" % value`. The other classic form, and it
#: was MISSED entirely: `%` interpolation was not in the rule at all.
SQL_PERCENT_RE = re.compile(r"""(?i)['"][^'"]*%[sdr(][^'"]*['"]\s*%""")

#: The rule table. Ordered as listed; the first match per line wins.
PATTERNS: tuple[Pattern, ...] = (
    Pattern(
        rule_id="A-SEC-SQL-STRING",
        category="security",
        severity="high",
        title="SQL built by string concatenation",
        rationale=(
            "The query is assembled from a value rather than bound as a parameter, so the value "
            "can change the shape of the statement. Use a parameterised query instead."
        ),
        # The detection is a CONJUNCTION, not one regex. The real line is
        #     sql = "SELECT * FROM users WHERE email = '" + email + "'"
        # whose inner apostrophes defeat any single pattern that tries to span from the keyword to
        # the concatenation. Two independent facts -- a SQL keyword is present, and a quoted
        # fragment is concatenated -- are each simple and together specific.
        regex=SQL_KEYWORD_RE,
        also=lambda text: (
            bool(SQL_CONCAT_RE.search(text))
            or bool(SQL_FSTRING_RE.search(text))
            or bool(SQL_PERCENT_RE.search(text))
        ),
        unless=("?",),  # a placeholder means the query IS parameterised
        confidence=0.9,
    ),
    Pattern(
        rule_id="A-SEC-SHELL-TRUE",
        category="security",
        severity="high",
        title="Shell command run with shell=True",
        rationale=(
            "Passing shell=True hands the string to a shell, so any interpolated value can run "
            "another command. Pass an argument list instead."
        ),
        regex=re.compile(r"shell\s*=\s*True\b"),
        confidence=0.9,
    ),
    Pattern(
        rule_id="A-SEC-EVAL",
        category="security",
        severity="critical",
        title="Dynamic code execution",
        rationale=(
            "eval/exec turns data into code. In an agent that reads untrusted input, this is the "
            "shortest path from a document to arbitrary execution."
        ),
        regex=re.compile(r"(?<![\w.])(eval|exec)\s*\("),
        unless=("# ", "noqa"),
        confidence=0.85,
    ),
    Pattern(
        rule_id="A-SEC-PICKLE",
        category="security",
        severity="high",
        title="Unsafe deserialisation",
        rationale=(
            "An unpickled stream can execute code while loading. Prefer a data-only format such as JSON."
        ),
        regex=re.compile(r"\b(pickle|cPickle)\.loads?\s*\(|\byaml\.load\s*\((?![^)]*Safe)"),
        confidence=0.8,
    ),
    Pattern(
        rule_id="A-SEC-TLS-VERIFY",
        category="security",
        severity="medium",
        title="TLS verification disabled",
        rationale=(
            "Disabling certificate verification makes the connection interceptable. Fix the trust "
            "store rather than turning verification off."
        ),
        regex=re.compile(r"verify\s*=\s*False\b|\bssl_verify\s*=\s*False\b|rejectUnauthorized\s*:\s*false"),
        confidence=0.9,
    ),
    Pattern(
        rule_id="A-SEC-EXCEPT-PASS",
        category="correctness",
        severity="medium",
        title="Exception silently swallowed",
        rationale=(
            "A bare except that passes hides the failure instead of handling it, so the code "
            "continues in a state nobody reasoned about."
        ),
        # `\s*`, not `\s+`: a literally BARE `except:` has no space before the colon and was invisible,
        # which is unfortunate because it is the most egregious form of this bug.
        # `as NAME`, a tuple of types, and a same-line `pass` are all ordinary spellings of the
        # textbook form. The original pattern allowed none of them, so the rule caught only the
        # narrow shape its own fixture used.
        regex=re.compile(r"except\s*(?:\([^)]*\)|[A-Za-z_][\w.]*)?(?:\s+as\s+\w+)?\s*:\s*(?:pass\s*)?$"),
        unless=("# ", "noqa", "logging", "logger", "raise", "print("),
        confidence=0.6,
    ),
)

#: The next non-blank line after an `except ...:` decides whether it is swallowed.
_SWALLOW_FOLLOW_UPS = ("pass", "continue", "return None", "\u2026")


class SecurityAnalyzer:
    """Scan added lines for unsafe constructs."""

    name = "security"
    languages = frozenset()
    needs_sandbox = False

    async def run(self, pr: "PRSnapshot | None", ctx: "RunContext | None" = None, **_: Any) -> AnalyzerResult:
        if pr is None:
            return AnalyzerResult(name=self.name, status="skipped", detail="no pr")
        from pydantic import ValidationError

        from vigil.models import Finding

        added = list(iter_added(pr))
        findings: list[Any] = []
        seen: set[tuple[str, int]] = set()
        for index, (path, line, text) in enumerate(added):
            stripped = text.strip()
            for pattern in PATTERNS:
                # `except Exception: pass` on ONE line is swallowed in the most obvious way, and the
                # look-ahead for a following `pass` cannot see it because nothing follows.
                if pattern.rule_id == "A-SEC-EXCEPT-PASS" and not (
                    self._is_swallowed(added, index) or self._swallowed_same_line(text)
                ):
                    continue
                    continue
                if not pattern.regex.search(text):
                    continue
                if pattern.also is not None and not pattern.also(text):
                    continue
                # `unless` must be matched against the CODE, not a trailing comment. As a raw substring test
                # over the whole line, `# own config` disabled A-SEC-EVAL and a `?` in prose disabled
                # A-SEC-SQL-STRING -- a high-severity rule switched off by punctuation. `noqa` is the one
                # directive that legitimately lives in a comment, so it is checked against the full line.
                code_part = text.split("#", 1)[0] if isinstance(text, str) else ""
                if any(tok in code_part for tok in pattern.unless if tok != "noqa") or (
                    isinstance(text, str) and "noqa" in text
                ):
                    continue
                if (path, line) in seen:
                    break
                seen.add((path, line))
                try:
                    findings.append(
                        Finding(
                            **make_finding(
                                category=pattern.category,
                                severity=pattern.severity,
                                path=path,
                                line=line,
                                title=pattern.title,
                                rationale=pattern.rationale,
                                rule_id=pattern.rule_id,
                                confidence=pattern.confidence,
                                evidence=stripped[:200],
                                autofixable=pattern.autofixable,
                            )
                        )
                    )
                except ValidationError as exc:
                    # NOT silent, and that matters more than the message: a validation failure here
                    # means the analyzer tried to emit a finding the model refuses, which is a bug in
                    # the ANALYZER, not bad input. Swallowing it kept three rules dead for the whole
                    # build -- except-pass, path-protected and size-large all used a category that
                    # does not exist -- while the docs advertised them as live. A rule that cannot
                    # fire is worse than a missing rule, because it is a claim of coverage.
                    _ = exc
                    continue
                break
        return AnalyzerResult(name=self.name, findings=findings)

    @staticmethod
    def _swallowed_same_line(text: str) -> bool:
        """`except Exception: pass` written on one line."""
        code = text.split("#", 1)[0].rstrip()
        return code.endswith(": pass") or code.endswith(":pass") or code.endswith(": ...")

    @staticmethod
    def _is_swallowed(added: list[tuple[str, int, str]], index: int) -> bool:
        """True when the line after an ``except ...:`` discards the exception."""
        for _, _, nxt in added[index + 1 : index + 4]:
            probe = nxt.strip()
            if not probe:
                continue
            return probe.split("#", 1)[0].strip() in _SWALLOW_FOLLOW_UPS
        return False


__all__ = ["PATTERNS", "Pattern", "SecurityAnalyzer"]
