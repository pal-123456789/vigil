"""Unit tests for :mod:`vigil.forge.diff` — unified-diff parsing and comment anchoring.

Contracts under test: MOD-00 §3 model shapes (``DiffLine``/``Hunk``/``FileDiff``/
``CommentableIndex``), the line-numbering rules of MOD-03 §5.3, the ``(path, side, line)``
anchoring rules of MOD-03 §5.4, and the two security predicates.

The numbering tests are the point of the file: a wrong ``new_no`` puts a review comment on
somebody else's line, so every expected pair is written out by hand rather than derived from
the code under test. Every expectation here is traceable to the module brief or to MOD-03;
where an implementation may legitimately choose differently (the exact spelling of a note,
``old_path`` for a modified file) the test does not pin it.
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from vigil.forge.diff import (
    build_commentable,
    count_changed_lines,
    detect_binary,
    file_diff_from_sides,
    is_valid_write_path,
    parse_unified_diff,
    unified_from_sides,
)
from vigil.models import DiffLine, FileDiff, Hunk

# --------------------------------------------------------------------------- #
# Fixtures: hand-written diffs with hand-computed expected line numbers.
# --------------------------------------------------------------------------- #

SINGLE = (
    "diff --git a/app.py b/app.py\n"
    "index 1111111..2222222 100644\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,4 +1,4 @@\n"
    " import os\n"
    "-x = 1\n"
    "+y = 2\n"
    " print(x)\n"
    " print(y)\n"
)

TWO_HUNKS = (
    "diff --git a/m.py b/m.py\n"
    "--- a/m.py\n"
    "+++ b/m.py\n"
    "@@ -1,3 +1,3 @@\n"
    " a\n"
    "-b\n"
    "+B\n"
    " c\n"
    "@@ -10,3 +10,4 @@ def tail():\n"
    " j\n"
    "-k\n"
    "+K\n"
    "+L\n"
    " m\n"
)

#: `,0` on the old side: a pure insertion, so the old counter must not move.
ZERO_LENGTH_SIDE = (
    "diff --git a/i.py b/i.py\n--- a/i.py\n+++ b/i.py\n@@ -2,0 +3,2 @@\n+x\n+y\n@@ -4,2 +6,2 @@\n p\n-q\n+r\n"
)

NEW_FILE = (
    "diff --git a/new.py b/new.py\n"
    "new file mode 100644\n"
    "index 0000000..e69de29\n"
    "--- /dev/null\n"
    "+++ b/new.py\n"
    "@@ -0,0 +1,3 @@\n"
    "+a\n"
    "+b\n"
    "+c\n"
)

DELETED_FILE = (
    "diff --git a/gone.py b/gone.py\n"
    "deleted file mode 100644\n"
    "--- a/gone.py\n"
    "+++ /dev/null\n"
    "@@ -1,2 +0,0 @@\n"
    "-x\n"
    "-y\n"
)

RENAME = "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py\n"

NO_NEWLINE = (
    "diff --git a/n.py b/n.py\n"
    "--- a/n.py\n"
    "+++ b/n.py\n"
    "@@ -1,2 +1,2 @@\n"
    " x\n"
    "-y\n"
    "\\ No newline at end of file\n"
    "+z\n"
    "\\ No newline at end of file\n"
)

CRLF = "diff --git a/c.py b/c.py\r\n--- a/c.py\r\n+++ b/c.py\r\n@@ -1,2 +1,2 @@\r\n a\r\n-b\r\n+c\r\n"

TWO_FILES = SINGLE + NEW_FILE

#: RIGHT line 4..9 are real file lines that no hunk covers, so they are not anchorable.
ANCHORS = (
    "diff --git a/svc.py b/svc.py\n"
    "--- a/svc.py\n"
    "+++ b/svc.py\n"
    "@@ -1,3 +1,3 @@\n"
    " one\n"
    "-two\n"
    "+TWO\n"
    " three\n"
    "@@ -10,3 +10,4 @@\n"
    " ten\n"
    "-eleven\n"
    "+ELEVEN\n"
    "+ELEVEN_B\n"
    " twelve\n"
)

#: The header-less fragment shape GitHub returns in a per-file ``patch`` field.
FILE_PATCH = "@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"


def _pairs(files: list[FileDiff], index: int = 0) -> list[tuple[int | None, int | None]]:
    return [(line.old_no, line.new_no) for hunk in files[index].hunks for line in hunk.lines]


def _texts(files: list[FileDiff], index: int = 0) -> list[str]:
    return [line.text for hunk in files[index].hunks for line in hunk.lines]


def _lines(files: list[FileDiff], index: int = 0) -> list[tuple[str, int | None, int | None, str]]:
    return [
        (line.kind, line.old_no, line.new_no, line.text) for hunk in files[index].hunks for line in hunk.lines
    ]


def _apply(file_diff: FileDiff, old_lines: list[str]) -> list[str]:
    """Reconstruct the new file by walking the hunks the way a patch tool would.

    Also pins the invariant of every consumed line: a ``ctx``/``del`` line's ``old_no`` must
    equal the old-file position it is consumed at.
    """
    out: list[str] = []
    cursor = 0
    for hunk in file_diff.hunks:
        start = hunk.old_start - 1 if hunk.old_len else hunk.old_start
        assert start >= cursor
        out.extend(old_lines[cursor:start])
        cursor = start
        for line in hunk.lines:
            if line.kind in ("ctx", "del"):
                assert line.old_no == cursor + 1
                cursor += 1
            if line.kind in ("ctx", "add"):
                out.append(line.text)
    out.extend(old_lines[cursor:])
    return out


def _body(text: str) -> list[str]:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


# --------------------------------------------------------------------------- #
# Line numbering (MOD-03 §5.3)
# --------------------------------------------------------------------------- #


def test_single_file_single_hunk_exact_line_numbers() -> None:
    files = parse_unified_diff(SINGLE)
    assert len(files) == 1
    file_diff = files[0]
    assert file_diff.path == "app.py"
    assert file_diff.status == "modified"
    assert (file_diff.additions, file_diff.deletions) == (1, 1)
    assert file_diff.eol == "lf"
    assert file_diff.is_binary is False

    assert len(file_diff.hunks) == 1
    hunk = file_diff.hunks[0]
    assert (hunk.old_start, hunk.old_len, hunk.new_start, hunk.new_len) == (1, 4, 1, 4)
    assert [line.kind for line in hunk.lines] == ["ctx", "del", "add", "ctx", "ctx"]
    assert _pairs(files) == [(1, 1), (2, None), (None, 2), (3, 3), (4, 4)]
    assert _texts(files) == ["import os", "x = 1", "y = 2", "print(x)", "print(y)"]


def test_add_del_and_context_carry_the_right_side_only() -> None:
    hunk = parse_unified_diff(SINGLE)[0].hunks[0]
    kinds = {line.kind for line in hunk.lines}
    assert kinds == {"add", "del", "ctx"}
    for line in hunk.lines:
        if line.kind == "add":
            assert line.new_no is not None
            assert line.old_no is None
        elif line.kind == "del":
            assert line.old_no is not None
            assert line.new_no is None
        else:
            assert line.old_no is not None
            assert line.new_no is not None


def test_second_hunk_numbering_continues_from_its_own_header() -> None:
    files = parse_unified_diff(TWO_HUNKS)
    # The classic off-by-N bug: the second hunk must re-seed from `@@ -10,3 +10,4 @@`,
    # and its trailing context line must be new_no 13 (12 after the two additions), not 12.
    assert _pairs(files, 0)[:4] == [(1, 1), (2, None), (None, 2), (3, 3)]
    assert _pairs(files, 0)[4:] == [(10, 10), (11, None), (None, 11), (None, 12), (12, 13)]
    hunk = files[0].hunks[1]
    assert (hunk.old_start, hunk.old_len, hunk.new_start, hunk.new_len) == (10, 3, 10, 4)
    assert (files[0].additions, files[0].deletions) == (3, 2)


def test_hunk_with_explicit_zero_length_side_keeps_both_counters() -> None:
    files = parse_unified_diff(ZERO_LENGTH_SIDE)
    assert _pairs(files, 0)[:2] == [(None, 3), (None, 4)]
    # The insertion must not move the old counter, so this hunk still starts at old line 4
    # and the deletion it contains is old line 5.
    assert _pairs(files, 0)[2:] == [(4, 6), (5, None), (None, 7)]
    first = files[0].hunks[0]
    assert (first.old_start, first.old_len, first.new_start, first.new_len) == (2, 0, 3, 2)


def test_hunk_header_with_omitted_lengths_defaults_to_one() -> None:
    text = "diff --git a/o.py b/o.py\n--- a/o.py\n+++ b/o.py\n@@ -5 +5 @@\n-a\n+b\n"
    hunk = parse_unified_diff(text)[0].hunks[0]
    assert (hunk.old_start, hunk.old_len, hunk.new_start, hunk.new_len) == (5, 1, 5, 1)
    assert _pairs(parse_unified_diff(text)) == [(5, None), (None, 5)]


def test_multiple_files_in_one_diff() -> None:
    files = parse_unified_diff(TWO_FILES)
    assert [file_diff.path for file_diff in files] == ["app.py", "new.py"]
    assert [file_diff.status for file_diff in files] == ["modified", "added"]
    assert _pairs(files, 0) == [(1, 1), (2, None), (None, 2), (3, 3), (4, 4)]
    assert _pairs(files, 1) == [(None, 1), (None, 2), (None, 3)]


def test_new_file_is_all_additions_and_old_path_is_the_sentinel() -> None:
    files = parse_unified_diff(NEW_FILE)
    assert len(files) == 1
    file_diff = files[0]
    assert file_diff.status == "added"
    assert file_diff.path == "new.py"
    assert file_diff.old_path is None  # the contract's "did not exist before" sentinel
    assert (file_diff.additions, file_diff.deletions) == (3, 0)
    assert all(line.kind == "add" and line.old_no is None for line in file_diff.hunks[0].lines)
    assert _pairs(files) == [(None, 1), (None, 2), (None, 3)]
    assert (file_diff.hunks[0].old_start, file_diff.hunks[0].old_len) == (0, 0)


def test_deleted_file_is_all_deletions() -> None:
    files = parse_unified_diff(DELETED_FILE)
    file_diff = files[0]
    assert file_diff.status == "removed"
    assert file_diff.path == "gone.py"
    assert (file_diff.additions, file_diff.deletions) == (0, 2)
    assert all(line.kind == "del" and line.new_no is None for line in file_diff.hunks[0].lines)
    assert _pairs(files) == [(1, None), (2, None)]
    assert (file_diff.hunks[0].new_start, file_diff.hunks[0].new_len) == (0, 0)


def test_rename_sets_both_paths() -> None:
    file_diff = parse_unified_diff(RENAME)[0]
    assert file_diff.status == "renamed"
    assert file_diff.path == "new.py"
    assert file_diff.old_path == "old.py"
    assert file_diff.hunks == []


def test_copy_sets_copied_status_and_both_paths() -> None:
    text = (
        "diff --git a/src/a.py b/src/b.py\n"
        "similarity index 90%\n"
        "copy from src/a.py\n"
        "copy to src/b.py\n"
        "--- a/src/a.py\n"
        "+++ b/src/b.py\n"
        "@@ -1 +1 @@\n"
        "-one\n"
        "+two\n"
    )
    file_diff = parse_unified_diff(text)[0]
    assert file_diff.status == "copied"
    assert (file_diff.path, file_diff.old_path) == ("src/b.py", "src/a.py")
    assert _pairs([file_diff]) == [(1, None), (None, 1)]


def test_mode_only_change_has_no_hunks() -> None:
    text = "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
    file_diff = parse_unified_diff(text)[0]
    assert file_diff.status == "mode_only"
    assert file_diff.hunks == []
    assert file_diff.path == "run.sh"


def test_binary_files_marker() -> None:
    text = (
        "diff --git a/img.png b/img.png\n"
        "index 1111111..2222222 100644\n"
        "Binary files a/img.png and b/img.png differ\n"
    )
    file_diff = parse_unified_diff(text)[0]
    assert file_diff.is_binary is True
    assert file_diff.status == "binary"
    assert file_diff.hunks == []


def test_git_binary_patch_block_is_skipped_and_the_next_file_still_parses() -> None:
    text = (
        "diff --git a/blob.bin b/blob.bin\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "GIT binary patch\n"
        "literal 8\n"
        "Pc$@iPzq~qV\n"
        "\n"
        "literal 0\n"
        "HcmV?d00001\n"
        "\n"
        "diff --git a/keep.py b/keep.py\n"
        "--- a/keep.py\n"
        "+++ b/keep.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    files = parse_unified_diff(text)
    assert [file_diff.path for file_diff in files] == ["blob.bin", "keep.py"]
    assert files[0].is_binary is True
    assert files[0].hunks == []
    assert _pairs(files, 1) == [(1, None), (None, 1)]


def test_no_newline_marker_is_flagged_and_not_a_content_line() -> None:
    files = parse_unified_diff(NO_NEWLINE)
    file_diff = files[0]
    # The marker is metadata about the line above it: it must not become a DiffLine and must
    # not move either counter.
    assert len(file_diff.hunks[0].lines) == 3
    assert _pairs(files) == [(1, 1), (2, None), (None, 2)]
    assert (file_diff.additions, file_diff.deletions) == (1, 1)
    assert all("No newline" not in line.text for line in file_diff.hunks[0].lines)
    # ... and it must be recorded somewhere on the FileDiff, since DiffLine has no field for it.
    assert any("no_newline" in note for note in file_diff.notes)


def test_crlf_input_parses_and_reports_eol() -> None:
    files = parse_unified_diff(CRLF)
    file_diff = files[0]
    assert file_diff.eol == "crlf"
    assert _texts(files) == ["a", "b", "c"]
    assert _pairs(files) == [(1, 1), (2, None), (None, 2)]
    assert "\r" not in "".join(_texts(files))


def test_eol_is_decided_per_file_not_per_diff() -> None:
    mixed = CRLF + SINGLE
    files = parse_unified_diff(mixed)
    assert [file_diff.path for file_diff in files] == ["c.py", "app.py"]
    assert files[0].eol == "crlf"
    assert files[1].eol == "lf"

    partly = "diff --git a/m.py b/m.py\r\n--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a\n+b\n"
    assert parse_unified_diff(partly)[0].eol == "mixed"


def test_empty_context_line_with_the_space_stripped_is_still_a_context_line() -> None:
    text = "diff --git a/e.py b/e.py\n--- a/e.py\n+++ b/e.py\n@@ -1,3 +1,3 @@\n a\n\n-b\n+c\n"
    files = parse_unified_diff(text)
    assert _pairs(files) == [(1, 1), (2, 2), (3, None), (None, 3)]


def test_per_file_patch_fragment_without_headers_is_not_parsed_as_a_file() -> None:
    # GitHub's per-file `patch` has hunks only. `parse_unified_diff` is the whole-diff entry
    # point; a fragment with no file header must not invent a file with a made-up path.
    files = parse_unified_diff(FILE_PATCH)
    assert files == [] or all(file_diff.path for file_diff in files)


def test_invalid_path_is_not_emitted_as_itself() -> None:
    text = "diff --git a/x.py b/x.py\n--- a/../../etc/passwd\n+++ b/../../etc/passwd\n@@ -1 +1 @@\n-a\n+b\n"
    file_diff = parse_unified_diff(text)[0]
    assert file_diff.path == "<invalid>"
    assert "invalid_path" in file_diff.notes


# --------------------------------------------------------------------------- #
# Malformed input: never raise, always note (MOD-03 §5.3)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        "not a diff at all\n",
        "--- only a minus header\n",
        "@@ -1,3 +1,3 @@\n",
        "diff --git a/x.py b/x.py\n",
        "diff --git a/x.py b/x.py\nnonsense header\nmore nonsense\n",
        "diff --git a/x.py b/x.py\n@@@ -1,2 -1,2 +1,2 @@@\n a\n-b\n+c\n",
        "diff --git a/x.py b/x.py\n@@ -99999999999999999999 +1 @@\n-a\n+b\n",
        "diff --git a/x.py b/x.py\n@@ -1,2 +1,2 @@\n" + "\xff garbage\n" * 3,
    ],
)
def test_malformed_input_never_raises(text: str) -> None:
    files = parse_unified_diff(text)
    assert isinstance(files, list)
    assert all(isinstance(file_diff, FileDiff) for file_diff in files)


def test_truncated_hunk_header_is_noted_and_the_file_survives() -> None:
    text = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,3 +1,3\n+oops\n+more\n"
    files = parse_unified_diff(text)
    assert len(files) == 1
    file_diff = files[0]
    assert file_diff.path == "x.py"
    assert file_diff.hunks == []
    assert file_diff.notes, "a malformed hunk header must be recorded in notes"


def test_short_hunk_body_is_dropped_not_kept_half_read() -> None:
    text = (
        "diff --git a/bad.py b/bad.py\n"
        "--- a/bad.py\n"
        "+++ b/bad.py\n"
        "@@ -1,5 +1,5 @@\n"
        " a\n"
        "-b\n"
        "+B\n"
        "diff --git a/good.py b/good.py\n"
        "--- a/good.py\n"
        "+++ b/good.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    files = parse_unified_diff(text)
    assert [file_diff.path for file_diff in files] == ["bad.py", "good.py"]
    # A hunk that ends before its declared length has untrustworthy line numbers, so it must
    # be dropped whole (MOD-03 §5.3) rather than kept for anchoring.
    assert files[0].hunks == []
    assert files[0].truncated is True
    assert files[0].notes
    assert files[1].hunks[0].lines[0].kind == "del"
    assert files[1].truncated is False


def test_combined_diff_is_dropped_and_noted() -> None:
    text = "diff --git a/x.py b/x.py\n@@@ -1,2 -1,2 +1,2 @@@\n a\n-b\n+c\n"
    file_diff = parse_unified_diff(text)[0]
    assert file_diff.hunks == []
    assert file_diff.truncated is True
    assert file_diff.notes


def test_filtered_file_with_no_hunks_has_no_phantom_hunks() -> None:
    files = parse_unified_diff("diff --git a/x.py b/x.py\n")
    assert len(files) == 1
    assert files[0].hunks == []


def test_garbage_lines_inside_a_file_are_ignored() -> None:
    text = (
        "diff --git a/x.py b/x.py\n"
        "this line means nothing\n"
        "--- a/x.py\n"
        "+++ b/x.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
        "trailing garbage\n"
    )
    files = parse_unified_diff(text)
    assert _pairs(files) == [(1, None), (None, 1)]


# --------------------------------------------------------------------------- #
# Counts, binary detection, path validation
# --------------------------------------------------------------------------- #


def test_count_changed_lines_counts_content_only() -> None:
    assert count_changed_lines(parse_unified_diff(SINGLE)) == (1, 1)
    assert count_changed_lines(parse_unified_diff(TWO_HUNKS)) == (3, 2)
    assert count_changed_lines(parse_unified_diff(NEW_FILE)) == (3, 0)
    assert count_changed_lines(parse_unified_diff(DELETED_FILE)) == (0, 2)
    assert count_changed_lines(parse_unified_diff(NO_NEWLINE)) == (1, 1)
    assert count_changed_lines([]) == (0, 0)
    assert count_changed_lines(parse_unified_diff(TWO_FILES)) == (4, 1)
    # `--- a/x` / `+++ b/x` must never be mistaken for one deletion and one addition.
    assert count_changed_lines(parse_unified_diff("diff --git a/x b/x\n--- a/x\n+++ b/x\n")) == (0, 0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("hello\nworld\n", False),
        (b"caf\xc3\xa9\n", False),
        (b"a\x00b", True),
        (b"\xff\xfe", True),
        ("Binary files a/x and b/x differ", True),
        ("diff --git a/x b/x\nBinary files a/x and b/x differ\n", True),
        ("GIT binary patch", True),
        ("caf\u00e9", False),
        ("\ud800", True),
        ("", False),
    ],
)
def test_detect_binary(value: str | bytes, expected: bool) -> None:
    assert detect_binary(value) is expected


@pytest.mark.parametrize(
    "path",
    ["src/a.py", "a/b/c.txt", "a-b_c.d", "docs/read me.md", "<invalid>", "x"],
)
def test_is_valid_write_path_accepts(path: str) -> None:
    assert is_valid_write_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../x",
        "a/../../x",
        "C:\\x",
        "C:/x",
        "a\\b",
        "a//b",
        "",
        "a\nb",
        "a\rb",
        "a\x00b",
        "..",
        ".",
        "a/./b",
        "./a",
        "a/",
        "/",
        "a/b/..",
    ],
)
def test_is_valid_write_path_rejects(path: str) -> None:
    assert is_valid_write_path(path) is False


def test_is_valid_write_path_rejects_non_strings() -> None:
    assert is_valid_write_path(None) is False  # type: ignore[arg-type]
    assert is_valid_write_path(b"src/a.py") is False  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# file_diff_from_sides / unified_from_sides
# --------------------------------------------------------------------------- #


def test_file_diff_from_sides_line_numbers_and_reconstruction() -> None:
    old_text = "alpha\nbeta\ngamma\ndelta\nepsilon\n"
    new_text = "alpha\nBETA\ngamma\ndelta\nZETA\nepsilon\n"
    file_diff = file_diff_from_sides("pkg/mod.py", "pkg/mod.py", old_text, new_text)

    assert file_diff.status == "modified"
    assert file_diff.path == "pkg/mod.py"
    # beta is replaced by BETA (one pair) and ZETA is inserted before the unchanged epsilon.
    assert (file_diff.additions, file_diff.deletions) == (2, 1)
    assert _pairs([file_diff]) == [
        (1, 1),
        (2, None),
        (None, 2),
        (3, 3),
        (4, 4),
        (None, 5),
        (5, 6),
    ]
    assert _apply(file_diff, _body(old_text)) == _body(new_text)


def test_file_diff_from_sides_new_and_deleted_files() -> None:
    added = file_diff_from_sides(None, "a/new.py", "", "one\ntwo\n")
    assert added.status == "added"
    assert added.old_path is None
    assert _pairs([added]) == [(None, 1), (None, 2)]
    assert (added.hunks[0].old_start, added.hunks[0].old_len) == (0, 0)

    removed = file_diff_from_sides("a/gone.py", None, "one\ntwo\n", "")
    assert removed.status == "removed"
    assert _pairs([removed]) == [(1, None), (2, None)]


def test_file_diff_from_sides_rename_and_binary_bodies() -> None:
    renamed = file_diff_from_sides("a/old.py", "a/new.py", "x\n", "y\n")
    assert (renamed.path, renamed.old_path) == ("a/new.py", "a/old.py")

    binary = file_diff_from_sides("a/x.png", "a/x.png", "\x00\x01", "\x00\x02")
    assert binary.is_binary is True
    assert binary.hunks == []


def test_file_diff_from_sides_respects_context() -> None:
    old_text = "".join(f"line{i}\n" for i in range(1, 21))
    new_text = old_text.replace("line10\n", "CHANGED\n")
    wide = file_diff_from_sides("f.txt", "f.txt", old_text, new_text, context=3)
    narrow = file_diff_from_sides("f.txt", "f.txt", old_text, new_text, context=1)
    assert (wide.hunks[0].old_start, wide.hunks[0].old_len) == (7, 7)
    assert (narrow.hunks[0].old_start, narrow.hunks[0].old_len) == (9, 3)
    assert _apply(narrow, _body(old_text)) == _body(new_text)


def test_round_trip_parse_unified_from_sides() -> None:
    old_text = "alpha\nbeta\ngamma\ndelta\nepsilon\n"
    new_text = "alpha\nBETA\ngamma\ndelta\nZETA\nepsilon\n"
    direct = file_diff_from_sides("pkg/mod.py", "pkg/mod.py", old_text, new_text)
    rendered = unified_from_sides("pkg/mod.py", "pkg/mod.py", old_text, new_text)

    assert rendered.startswith("diff --git a/pkg/mod.py b/pkg/mod.py\n")
    assert "-1" in rendered

    parsed = parse_unified_diff(rendered)
    assert len(parsed) == 1
    round_tripped = parsed[0]
    assert round_tripped.status == direct.status
    assert round_tripped.path == direct.path
    assert round_tripped.eol == direct.eol
    assert (round_tripped.additions, round_tripped.deletions) == (direct.additions, direct.deletions)
    assert len(round_tripped.hunks) == len(direct.hunks)
    for got, want in zip(round_tripped.hunks, direct.hunks, strict=True):
        assert (got.old_start, got.old_len, got.new_start, got.new_len) == (
            want.old_start,
            want.old_len,
            want.new_start,
            want.new_len,
        )
        assert [(line.kind, line.old_no, line.new_no, line.text) for line in got.lines] == [
            (line.kind, line.old_no, line.new_no, line.text) for line in want.lines
        ]
    assert _apply(round_tripped, _body(old_text)) == _body(new_text)


def test_round_trip_for_new_file_and_crlf() -> None:
    rendered = unified_from_sides(None, "new.py", "", "one\ntwo\n")
    parsed = parse_unified_diff(rendered)[0]
    assert parsed.status == "added"
    assert parsed.old_path is None
    assert _pairs([parsed]) == [(None, 1), (None, 2)]

    crlf_rendered = unified_from_sides("a/c.py", "a/c.py", "a\r\nb\r\n", "a\r\nB\r\n")
    crlf_parsed = parse_unified_diff(crlf_rendered)[0]
    assert crlf_parsed.eol == "crlf"
    assert _pairs([crlf_parsed]) == [(1, 1), (2, None), (None, 2)]
    assert _texts([crlf_parsed]) == ["a", "b", "B"]


def test_round_trip_of_identical_bodies_is_empty_or_a_single_file() -> None:
    rendered = unified_from_sides("f.txt", "f.txt", "same\n", "same\n")
    parsed = parse_unified_diff(rendered)
    assert parsed == [] or parsed[0].hunks == []
    file_diff = file_diff_from_sides("f.txt", "f.txt", "same\n", "same\n")
    assert file_diff.hunks == []
    assert (file_diff.additions, file_diff.deletions) == (0, 0)


# --------------------------------------------------------------------------- #
# build_commentable (MOD-03 §5.4)
# --------------------------------------------------------------------------- #


def test_build_commentable_shape_and_lookups() -> None:
    files = parse_unified_diff(ANCHORS)
    index = build_commentable(files)
    path = "svc.py"

    # models.py:380 declares `lines: dict[str, dict[Side, dict[int, int]]]` — path -> side ->
    # line -> hunk_id, which is what can_comment and same_hunk read (models.py:385-392).
    assert index.lines[path]["RIGHT"] == {1: 0, 2: 0, 3: 0, 10: 1, 11: 1, 12: 1, 13: 1}
    assert index.lines[path]["LEFT"] == {1: 0, 2: 0, 3: 0, 10: 1, 11: 1, 12: 1}
    assert index.hunks[path] == files[0].hunks


def test_can_comment_inside_a_hunk_and_not_outside() -> None:
    index = build_commentable(parse_unified_diff(ANCHORS))
    path = "svc.py"

    assert index.can_comment(path, 1) is True
    assert index.can_comment(path, 2) is True  # an added line
    assert index.can_comment(path, 3) is True
    assert index.can_comment(path, 10) is True
    assert index.can_comment(path, 13) is True

    assert index.can_comment(path, 0) is False
    assert index.can_comment(path, 4) is False  # a gap inside the file, outside every hunk
    assert index.can_comment(path, 9) is False
    assert index.can_comment(path, 99) is False
    assert index.can_comment("other.py", 1) is False

    # LEFT is the old-file numbering: 11 is a deleted line, 13 exists only in the new file.
    assert index.can_comment(path, 11, "LEFT") is True
    assert index.can_comment(path, 13, "LEFT") is False


def test_same_hunk_is_true_inside_one_hunk_and_false_across_hunks() -> None:
    index = build_commentable(parse_unified_diff(ANCHORS))
    path = "svc.py"

    assert index.same_hunk(path, 1, 3) is True
    assert index.same_hunk(path, 1, 2) is True
    assert index.same_hunk(path, 10, 13) is True
    assert index.same_hunk(path, 3, 10) is False
    assert index.same_hunk(path, 2, 11) is False
    assert index.same_hunk(path, 4, 5) is False
    assert index.same_hunk(path, 5, 4) is False


def test_build_commentable_excludes_binary_and_hunkless_files() -> None:
    binary = parse_unified_diff("diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n")
    renamed = parse_unified_diff(RENAME)
    index = build_commentable([*binary, *renamed])
    assert index.lines == {}
    assert index.hunks == {}


def test_build_commentable_excludes_truncated_files() -> None:
    truncated = parse_unified_diff(
        "diff --git a/bad.py b/bad.py\n--- a/bad.py\n+++ b/bad.py\n@@ -1,5 +1,5 @@\n a\n-b\n+B\n"
    )
    assert truncated[0].truncated is True
    index = build_commentable(truncated)
    assert index.lines == {}


# --------------------------------------------------------------------------- #
# Properties
# --------------------------------------------------------------------------- #

#: Line content must not smuggle in a terminator or a NUL, or the property would be about
#: EOL/binary handling rather than about the diff algorithm.
_LINE = st.text(alphabet=st.characters(blacklist_characters="\r\n\x00"), max_size=8)

_RAW_TEXT = st.lists(st.text(), max_size=40).map("\n".join)


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_RAW_TEXT)
def test_parse_unified_diff_never_raises_on_random_text(text: str) -> None:
    files = parse_unified_diff(text)
    assert isinstance(files, list)
    for file_diff in files:
        assert isinstance(file_diff, FileDiff)
        for hunk in file_diff.hunks:
            assert isinstance(hunk, Hunk)
            for line in hunk.lines:
                assert isinstance(line, DiffLine)
                if line.old_no is not None:
                    assert line.old_no >= 1
                if line.new_no is not None:
                    assert line.new_no >= 1
                if line.kind == "add":
                    assert line.old_no is None and line.new_no is not None
                elif line.kind == "del":
                    assert line.new_no is None and line.old_no is not None
                else:
                    assert line.old_no is not None and line.new_no is not None


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(_LINE, max_size=12), st.lists(_LINE, max_size=12))
def test_generated_diff_round_trips_and_applies(old_lines: list[str], new_lines: list[str]) -> None:
    old_text = "".join(f"{line}\n" for line in old_lines)
    new_text = "".join(f"{line}\n" for line in new_lines)

    direct = file_diff_from_sides("f.txt", "f.txt", old_text, new_text)
    assert _apply(direct, old_lines) == new_lines
    assert (direct.additions, direct.deletions) == (
        sum(1 for hunk in direct.hunks for line in hunk.lines if line.kind == "add"),
        sum(1 for hunk in direct.hunks for line in hunk.lines if line.kind == "del"),
    )

    rendered = unified_from_sides("f.txt", "f.txt", old_text, new_text)
    parsed = parse_unified_diff(rendered)
    if old_text == new_text:
        assert parsed == [] or parsed[0].hunks == []
        return
    assert len(parsed) == 1
    assert _apply(parsed[0], old_lines) == new_lines
    assert _lines(parsed) == _lines([direct])


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(_LINE, max_size=10))
def test_generated_diff_of_a_file_against_itself_is_empty(lines: list[str]) -> None:
    text = "".join(f"{line}\n" for line in lines)
    file_diff = file_diff_from_sides("f.txt", "f.txt", text, text)
    assert file_diff.hunks == []
    assert (file_diff.additions, file_diff.deletions) == (0, 0)


def test_line_diff_is_minimal_on_a_known_case() -> None:
    # a b c d e f -> a c d g f : the LCS has length 4, so the shortest edit script is three
    # ops (drop b, drop e, add g). A greedy or off-by-one LCS would report more.
    old_text = "a\nb\nc\nd\ne\nf\n"
    new_text = "a\nc\nd\ng\nf\n"
    file_diff = file_diff_from_sides("f.txt", "f.txt", old_text, new_text)
    assert (file_diff.additions, file_diff.deletions) == (1, 2)
    assert _apply(file_diff, _body(old_text)) == _body(new_text)
    assert _pairs([file_diff]) == [(1, 1), (2, None), (3, 2), (4, 3), (5, None), (None, 4), (6, 5)]
