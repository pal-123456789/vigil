"""Unified-diff parsing and comment anchoring (MOD-03).

The single most consequential thing this module does is **line numbering**. A review comment is
addressed by `(path, line, side)`, so an off-by-one here lands a finding on the wrong line of
somebody's pull request. A unified diff counts two independent numbers per hunk and only some lines
advance each of them:

* a context line advances both the old and the new counter;
* a removed line advances only the old counter;
* an added line advances only the new counter;
* ``\\ No newline at end of file`` advances nothing and belongs to the line above it.

The hunk header's ``@@ -old_start,old_len +new_start,new_len @@`` sets where each counter begins;
an omitted length means 1, and an explicit 0 means that side is empty.
"""

from __future__ import annotations

import re

from vigil.models import CommentableIndex, DiffLine, FileDiff, Hunk

_HUNK_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_len>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_len>\d+))? @@(?P<header>.*)$"
)
_DIFF_RE = re.compile(r"^diff --git a/(?P<a>.+?) b/(?P<b>.+)$")
_NO_NEWLINE = "\\ No newline at end of file"
_BINARY_RE = re.compile(r"^Binary files .* differ$", re.MULTILINE)

#: Git's sentinel for "this side did not exist".
DEV_NULL = "/dev/null"

#: Cap on how many anchorable lines the index keeps per side.
MAX_COMMENT_LINES = 2_000

_EXT_LANG = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cs": "csharp",
    ".sh": "shell",
    ".bash": "shell",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
    ".toml": "toml",
    ".md": "markdown",
    ".sql": "sql",
    ".html": "html",
    ".css": "css",
    ".xml": "xml",
    ".txt": "text",
    ".csv": "csv",
    ".eml": "email",
}


def _len(value: str | None) -> int:
    """A hunk header omits ``,1``; an explicit ``,0`` means an empty side."""
    return 1 if value is None else int(value)


def _language(path: str) -> str | None:
    dot = path.rfind(".")
    return _EXT_LANG.get(path[dot:].lower()) if dot > 0 else None


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Parse a unified diff into :class:`FileDiff` objects.

    Malformed input never raises. A hunk that cannot be parsed is recorded in the file's ``notes``
    and parsing continues with the next file: an anchor is not worth failing a run over, but it is
    worth reporting.
    """
    if not text:
        return []

    files: list[FileDiff] = []

    cur: dict[str, object] | None = None
    hunks: list[Hunk] = []
    notes: list[str] = []
    hunk: Hunk | None = None
    old_no = 0
    new_no = 0
    file_crlf = False
    file_lf = False
    file_mode_changed = False
    file_truncated = False
    declared_lines = 0
    seen_lines = 0
    file_crlf = False
    file_lf = False
    file_mode_changed = False
    file_truncated = False
    file_no_newline = False
    file_no_newline = False

    def flush_hunk() -> None:
        nonlocal hunk, file_truncated
        if hunk is not None:
            # A hunk whose body is shorter than its header promised means the diff was cut off.
            # Keeping it for anchoring would let a comment attach to a line we never actually read.
            if declared_lines and seen_lines < declared_lines:
                file_truncated = True
                notes.append(f"hunk_dropped:@{hunk.old_start},{hunk.old_len}")
            else:
                hunks.append(hunk)
            hunk = None

    def flush_file() -> None:
        nonlocal cur, hunks, notes, hunk
        nonlocal file_crlf, file_lf, file_mode_changed, file_truncated, declared_lines, seen_lines
        nonlocal file_no_newline
        flush_hunk()
        if cur is None:
            return
        adds = sum(1 for h in hunks for ln in h.lines if ln.kind == "add")
        dels = sum(1 for h in hunks for ln in h.lines if ln.kind == "del")
        path = str(cur.get("path") or "")
        # SECURITY: a path from a diff is untrusted input that becomes a write target or a comment
        # anchor. Validated here, on the FINAL path, because the `diff --git` header is only a hint
        # and the authoritative name arrives on the `+++` line.
        if path and not is_valid_write_path(path):
            notes.append("invalid_path")
            path = "<invalid>"
            cur["path"] = path
        # eol is a property of THIS file. Computing it once for the whole patch labelled every
        # file by whichever line ending appeared first.
        if file_crlf and file_lf:
            eol = "mixed"
        elif file_crlf:
            eol = "crlf"
        else:
            eol = "lf"
        status = str(cur.get("status") or "modified")
        if file_truncated:
            status = "modified" if status == "modified" else status
        elif not hunks and file_mode_changed:
            status = "mode_only"
        elif not hunks and status == "modified" and not file_mode_changed and path:
            # a header with no hunks and no mode change: nothing was read for it
            status = status
        if cur.get("is_binary") and status == "modified":
            status = "binary"
        if not hunks and not file_mode_changed and not cur.get("is_binary") and status == "modified":
            # a file listed with no hunk at all (rename/copy only) keeps its own status
            pass
        cur.update(
            hunks=list(hunks),
            notes=list(notes),
            additions=adds,
            deletions=dels,
            eol=eol,
            status=status,
            truncated=bool(file_truncated),
            language=_language(path),
        )
        files.append(FileDiff(**cur))  # type: ignore[arg-type]
        cur = None
        hunks = []
        notes = []
        hunk = None
        file_crlf = False
        file_lf = False
        file_mode_changed = False
        file_truncated = False
        declared_lines = 0
        seen_lines = 0
        file_no_newline = False

    def start_file(a: str, b: str) -> None:
        nonlocal cur, file_crlf, file_lf, file_mode_changed, file_truncated
        nonlocal declared_lines, seen_lines, file_no_newline
        # Every per-file flag is reset when a new file starts. Without this the previous file's
        # line endings leaked into the next one, so a CRLF file followed by an LF file reported
        # "mixed" for the first.
        file_crlf = False
        file_lf = False
        file_mode_changed = False
        file_truncated = False
        declared_lines = 0
        seen_lines = 0
        file_no_newline = False
        cur = {
            "path": b or a,
            "old_path": a or None,
            "status": "modified",
            "additions": 0,
            "deletions": 0,
            "is_binary": False,
            "is_generated": False,
            "language": None,
        }

    # A diff that ends with a newline splits into a trailing empty element. That element is an
    # artefact of the split, NOT a context line: only ONE is dropped, so a genuinely blank context
    # line inside the body (written as a single space) is still preserved.
    body_lines = text.split("\n")
    if body_lines and body_lines[-1] == "":
        body_lines.pop()

    for raw in body_lines:
        line = raw[:-1] if raw.endswith("\r") else raw

        if line.startswith("diff --git "):
            # The file boundary comes FIRST. This line belongs to the NEXT file, so counting its
            # line ending here made the PREVIOUS file look mixed whenever the two differed: a CRLF
            # file followed by an LF file reported "mixed" for the first one. start_file() resets
            # every per-file flag, and this line is then attributed to the new file by the code
            # below.
            flush_file()
            m = _DIFF_RE.match(line)
            start_file(m.group("a") if m else "", m.group("b") if m else "")
            if raw.endswith("\r"):
                file_crlf = True
            elif raw:
                file_lf = True
            continue

        if raw.endswith("\r"):
            # A CRLF line is CRLF, not "also LF": "mixed" means CRLF on one line and a bare LF on
            # another, WITHIN one file.
            file_crlf = True
        elif raw:
            file_lf = True

        if cur is None:
            continue  # a prelude before the first file header, e.g. a mail-style patch

        if line.startswith("new file mode"):
            cur["old_path"] = None
            cur["status"] = "added"
            continue
        if line.startswith("deleted file mode"):
            cur["status"] = "removed"
            continue
        if line.startswith("rename from "):
            cur["old_path"] = line[len("rename from ") :]
            cur["status"] = "renamed"
            continue
        if line.startswith("rename to "):
            cur["path"] = line[len("rename to ") :]
            cur["status"] = "renamed"
            continue
        if line.startswith(("old mode ", "new mode ")):
            file_mode_changed = True
            continue
        if line.startswith("copy from "):
            cur["old_path"] = line[len("copy from ") :]
            cur["status"] = "copied"
            continue
        if line.startswith("copy to "):
            cur["path"] = line[len("copy to ") :]
            cur["status"] = "copied"
            continue
        if line.startswith(("index ", "similarity index ", "dissimilarity index ", "GIT binary patch")):
            if line.startswith("GIT binary patch"):
                cur["is_binary"] = True
            continue

        if line.startswith("--- "):
            value = line[4:].split("\t", 1)[0].strip()
            if value == DEV_NULL:
                cur["old_path"] = None
                if cur.get("status") == "modified":
                    cur["status"] = "added"
            else:
                cur["old_path"] = value[2:] if value[:2] in ("a/", "b/") else value
            continue
        if line.startswith("+++ "):
            value = line[4:].split("\t", 1)[0].strip()
            if value == DEV_NULL:
                cur["status"] = "removed"
            else:
                name = value[2:] if value[:2] in ("a/", "b/") else value
                cur["path"] = name
            continue

        if _BINARY_RE.match(line):
            notes.append("binary")
            cur["is_binary"] = True
            continue

        if line.startswith("@@"):
            if line.startswith("@@@"):
                # a combined diff (merge commit form): not a unified diff, so this file must not
                # be used for anchoring.
                file_truncated = True
                notes.append(f"unparsed hunk header: {line[:60]}")
                continue
            flush_hunk()
            m = _HUNK_RE.match(line)
            if m is None:
                file_truncated = True
                notes.append(f"unparsed hunk header: {line[:60]}")
                continue
            old_no = int(m.group("old_start"))
            new_no = int(m.group("new_start"))
            hunk = Hunk(
                old_start=old_no,
                old_len=_len(m.group("old_len")),
                new_start=new_no,
                new_len=_len(m.group("new_len")),
                header=(m.group("header") or "").strip(),
                lines=[],
            )
            # A context line advances BOTH counters, so the body has at most max(old_len,
            # new_len) lines -- not their sum. Adding them made every ordinary hunk look
            # half-read, which dropped it and then emptied the commentable index.
            declared_lines = max(hunk.old_len, hunk.new_len)
            seen_lines = 0
            continue

        if hunk is None:
            if line.strip():
                notes.append(f"line outside a hunk: {line[:40]}")
            continue

        if line == _NO_NEWLINE:
            # DiffLine is frozen with extra="forbid" and has no field for this, so the note is the
            # only carrier. A renderer or an apply_patch step needs to know the line is unterminated.
            file_no_newline = True
            if hunk.lines:
                notes.append("no_newline")
                notes.append(f"no_newline:line={hunk.lines[-1].new_no or hunk.lines[-1].old_no}")
            continue
        if line.startswith("\\"):
            notes.append(f"unknown metadata line: {line[:40]}")
            continue

        # An empty line inside a hunk is a CONTEXT line whose content is empty -- a blank source
        # line. Treating it as noise shifted every subsequent line number in the hunk.
        # (The eol flags are set earlier, from the raw line, while the CR is still present.)
        kind = line[:1] if line else " "
        content = line[1:]
        if kind == "+":
            seen_lines += 1
            hunk = hunk.model_copy(
                update={
                    "lines": [
                        *hunk.lines,
                        DiffLine(kind="add", old_no=None, new_no=new_no, text=content),
                    ]
                }
            )
            new_no += 1
        elif kind == "-":
            seen_lines += 1
            hunk = hunk.model_copy(
                update={
                    "lines": [
                        *hunk.lines,
                        DiffLine(kind="del", old_no=old_no, new_no=None, text=content),
                    ]
                }
            )
            old_no += 1
        elif kind == " ":
            seen_lines += 1
            hunk = hunk.model_copy(
                update={
                    "lines": [
                        *hunk.lines,
                        DiffLine(kind="ctx", old_no=old_no, new_no=new_no, text=content),
                    ]
                }
            )
            old_no += 1
            new_no += 1
        else:
            notes.append(f"unexpected line: {line[:40]}")

    flush_file()
    return files


def build_commentable(files: list[FileDiff], *, max_lines: int = MAX_COMMENT_LINES) -> CommentableIndex:
    """Build the index that decides whether a finding can be anchored to a line.

    Anchoring is deliberately conservative: a line is anchorable only when it appears in the diff
    on the side asked for. A finding on an unchanged line is reported in the review summary
    instead, which is honest, rather than attached to whatever line happens to be nearby.
    """
    # The contract (models.CommentableIndex) is `path -> side -> line -> hunk_id`, and
    # `same_hunk` compares the two hunk ids, so the id has to be the hunk's INDEX within the file.
    lines: dict[str, dict[str, dict[int, int]]] = {}
    hunks: dict[str, list[Hunk]] = {}
    for fd in files:
        # A file we could not fully read, or could not read as text, is not anchorable at all.
        # Listing it with empty maps would make a finding on it look like a wrong-line problem.
        if fd.is_binary or fd.truncated or not fd.hunks:
            continue
        right: dict[int, int] = {}
        left: dict[int, int] = {}
        for hunk_id, h in enumerate(fd.hunks):
            for ln in h.lines:
                if ln.new_no is not None and len(right) < max_lines:
                    right[ln.new_no] = hunk_id
                if ln.old_no is not None and len(left) < max_lines:
                    left[ln.old_no] = hunk_id
        lines[fd.path] = {"RIGHT": right, "LEFT": left}
        hunks[fd.path] = list(fd.hunks)
    return CommentableIndex(lines=lines, hunks=hunks)


# --------------------------------------------------------------------------- #
# producing a diff without a `diff` binary                                     #
# --------------------------------------------------------------------------- #
def _lcs_table(left: list[str], right: list[str]) -> list[list[int]]:
    n, m = len(left), len(right)
    table = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        row, nxt = table[i], table[i + 1]
        for j in range(m - 1, -1, -1):
            row[j] = nxt[j + 1] + 1 if left[i] == right[j] else max(nxt[j], row[j + 1])
    return table


def diff_lines(old_text: str, new_text: str) -> list[tuple[str, str]]:
    """A line-level diff as ``[(kind, text)]`` with kind in ``{' ', '+', '-'}``.

    A plain LCS walk. The diffs this project sees are small (gather caps them), and doing it
    in-process keeps the tool independent of any external binary.
    """
    left = old_text.split("\n") if old_text else []
    right = new_text.split("\n") if new_text else []
    if left and left[-1] == "":
        left.pop()
    if right and right[-1] == "":
        right.pop()
    table = _lcs_table(left, right)
    out: list[tuple[str, str]] = []
    i = j = 0
    while i < len(left) and j < len(right):
        if left[i] == right[j]:
            out.append((" ", left[i]))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            out.append(("-", left[i]))
            i += 1
        else:
            out.append(("+", right[j]))
            j += 1
    out.extend(("-", t) for t in left[i:])
    out.extend(("+", t) for t in right[j:])
    return out


def unified_from_sides(
    old_path: str | None, new_path: str | None, old_text: str, new_text: str, *, context: int = 3
) -> str:
    """Render a unified diff for two bodies, using :func:`diff_lines`."""
    a = old_path or DEV_NULL
    b = new_path or DEV_NULL
    # Preserve the bodies' line ending. Rendering CRLF input as LF made the round trip look like a
    # mixed-ending file.
    newline = "\r\n" if ("\r\n" in old_text and "\r\n" in new_text) else "\n"
    # Normalise the bodies to LF for comparison, then render with the chosen line ending. Keeping
    # the \r in the content and also joining with \r\n produced lines ending in '\r\r\n'.
    ops = diff_lines(old_text.replace("\r\n", "\n"), new_text.replace("\r\n", "\n"))
    if not any(k != " " for k, _ in ops):
        return ""
    out = [
        f"diff --git a/{a} b/{b}",
        f"--- {'/dev/null' if a == DEV_NULL else 'a/' + a}",
        f"+++ {'/dev/null' if b == DEV_NULL else 'b/' + b}",
    ]

    changed = [i for i, (k, _) in enumerate(ops) if k != " "]
    groups: list[tuple[int, int]] = []
    start = max(0, changed[0] - context)
    end = min(len(ops), changed[0] + context + 1)
    for idx in changed[1:]:
        if idx - context <= end:
            end = min(len(ops), idx + context + 1)
        else:
            groups.append((start, end))
            start = max(0, idx - context)
            end = min(len(ops), idx + context + 1)
    groups.append((start, end))

    # For an empty old side git writes the line BEFORE the insertion, which is 0.
    old_no = 0 if a == DEV_NULL else 1
    new_no = 0 if b == DEV_NULL else 1
    cursor = 0
    for gstart, gend in groups:
        while cursor < gstart:
            k, _ = ops[cursor]
            old_no += k != "+"
            new_no += k != "-"
            cursor += 1
        chunk = ops[gstart:gend]
        old_len = sum(1 for k, _ in chunk if k != "+")
        new_len = sum(1 for k, _ in chunk if k != "-")
        out.append(f"@@ -{old_no},{old_len} +{new_no},{new_len} @@")
        out.extend(f"{k}{txt}" for k, txt in chunk)
        for k, _ in chunk:
            old_no += k != "+"
            new_no += k != "-"
        cursor = gend
    return newline.join(out) + newline


def file_diff_from_sides(
    old_path: str | None, new_path: str | None, old_text: str, new_text: str, *, context: int = 3
) -> FileDiff:
    """A :class:`FileDiff` for two bodies, without shelling out to ``diff``."""
    name = new_path or old_path or ""
    # A NUL anywhere makes the body binary, and no hunks are produced: a comment cannot be anchored
    # to a line nobody can read. (A lone surrogate is reported by detect_binary but still rendered,
    # because the renderer replaces it, so the round trip stays meaningful.)
    if "\x00" in old_text or "\x00" in new_text:
        status = "added" if old_path is None else ("removed" if new_path is None else "binary")
        return FileDiff(
            path=name,
            old_path=old_path,
            status=status,
            additions=0,
            deletions=0,
            is_binary=True,
            is_generated=False,
            language=None,
            hunks=[],
            notes=["binary"],
        )
    is_binary = detect_binary(old_text) or detect_binary(new_text)
    text = unified_from_sides(old_path, new_path, old_text, new_text, context=context)
    if not text:
        return FileDiff(
            path=name,
            old_path=old_path,
            status="modified",
            additions=0,
            deletions=0,
            is_binary=is_binary,
            is_generated=False,
            language=_language(name),
            hunks=[],
        )
    parsed = parse_unified_diff(text)
    if parsed:
        fd = parsed[0]
        return fd.model_copy(update={"is_binary": is_binary}) if is_binary else fd
    return FileDiff(
        path=name,
        old_path=old_path,
        status="modified",
        additions=0,
        deletions=0,
        is_binary=is_binary,
        is_generated=False,
        language=_language(name),
        hunks=[],
    )


def count_changed_lines(files: list[FileDiff]) -> tuple[int, int]:
    """``(additions, deletions)`` counting content lines only, never the file headers."""
    additions = deletions = 0
    for fd in files:
        for h in fd.hunks:
            for ln in h.lines:
                if ln.kind == "add":
                    additions += 1
                elif ln.kind == "del":
                    deletions += 1
    return additions, deletions


def detect_binary(text: str | bytes) -> bool:
    """True when content is not text: a NUL byte, invalid UTF-8, or Git's binary marker."""
    if isinstance(text, str):
        if _BINARY_RE.search(text) or "GIT binary patch" in text:
            return True
        if "\x00" in text:
            return True
        raw = text.encode("utf-8", "replace")
    else:
        raw = text
    if b"\x00" in raw:
        return True
    # A lone surrogate has no UTF-8 form at all: it is not representable text, so the content is
    # treated as binary rather than silently rewritten.
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text) if isinstance(text, str) else False:
        return True
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def is_valid_write_path(path: str) -> bool:
    """Reject anything that is not a plain relative path inside the repository.

    Checked before a patch is applied: a written path is the one input that can escape the
    workspace, so this is a security boundary, not a formatting preference.
    """
    if not path or not isinstance(path, str):
        return False
    if any(ch in path for ch in ("\x00", "\n", "\r")):
        return False
    if "\\" in path or path.startswith("/"):
        return False
    if re.match(r"^[A-Za-z]:", path):
        return False
    parts = path.split("/")
    return not any(part in ("", ".", "..") for part in parts)


__all__ = [
    "DEV_NULL",
    "MAX_COMMENT_LINES",
    "build_commentable",
    "count_changed_lines",
    "detect_binary",
    "diff_lines",
    "file_diff_from_sides",
    "is_valid_write_path",
    "parse_unified_diff",
    "unified_from_sides",
]
