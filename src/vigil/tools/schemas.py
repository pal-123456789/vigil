"""Input/output models for the tools (MOD-00 §4).

Every tool declares its argument model explicitly. The dispatcher validates with
``model_validate(args, strict=True)`` and turns a mismatch into a DENY (``R-SCHEMA``) before the
policy engine is even consulted, so an argument that does not fit the declared shape can never
reach a handler.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_FORBID = ConfigDict(frozen=True, extra="forbid")

#: A git object id in the only form the tools accept.
SHA_RE = r"^[0-9a-f]{40}$"
REPO_RE = r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$"


class GetPRArgs(BaseModel):
    model_config = _FORBID

    repo: str = Field(pattern=REPO_RE)
    pr: int = Field(ge=1)


class GetPRResult(BaseModel):
    model_config = _FORBID

    repo: str
    pr: int
    head_sha: str
    base_sha: str
    title: str
    body: str
    additions: int = 0
    deletions: int = 0
    files: int = 0


class GetDiffArgs(BaseModel):
    model_config = _FORBID

    repo: str = Field(pattern=REPO_RE)
    pr: int = Field(ge=1)
    head_sha: str = Field(pattern=SHA_RE)


class GetDiffResult(BaseModel):
    model_config = _FORBID

    files: int = 0
    additions: int = 0
    deletions: int = 0
    binary: int = 0
    truncated: bool = False


class GetCIStateArgs(BaseModel):
    model_config = _FORBID

    repo: str = Field(pattern=REPO_RE)
    sha: str = Field(pattern=SHA_RE)


class GetCIStateResult(BaseModel):
    model_config = _FORBID

    state: str
    failed_jobs: int = 0


class ScreenTextArgs(BaseModel):
    model_config = _FORBID

    fid: str = Field(min_length=1, max_length=64)
    text: str = Field(max_length=2_000_000)


class ScreenTextResult(BaseModel):
    model_config = _FORBID

    signals: list[str] = []
    canaries: list[str] = []
    decision: str = "allow"
    removed_invisible: int = 0
    removed_tags: int = 0


class NoArgs(BaseModel):
    model_config = _FORBID


class EmptyResult(BaseModel):
    model_config = _FORBID

    ok: bool = True


# --------------------------------------------------------------------------- #
# the review tools                                                             #
# --------------------------------------------------------------------------- #
class ReviewCommentArg(BaseModel):
    """One line comment, as the model of a comment rather than the model of a finding.

    A comment is addressed by (path, line, side); a finding is an observation. Keeping them apart
    means a tool cannot post a comment with no line, which GitHub would reject anyway.
    """

    model_config = _FORBID

    path: str = Field(min_length=1, max_length=500)
    line: int = Field(ge=1)
    side: Literal["RIGHT", "LEFT"] = "RIGHT"
    body: str = Field(min_length=1, max_length=20_000)
    finding_ids: list[str] = []


class StageReviewArgs(BaseModel):
    model_config = _FORBID

    commit_id: str = Field(pattern=SHA_RE)
    comments: list[ReviewCommentArg] = Field(default_factory=list, max_length=60)
    summary_md: str = Field(min_length=1, max_length=60_000)
    accept_heads: list[str] = []


class StageReviewResult(BaseModel):
    model_config = _FORBID

    review_id: str
    comments: int = 0
    state: str = "PENDING"


class SubmitReviewArgs(BaseModel):
    model_config = _FORBID

    review_id: str = Field(min_length=1, max_length=64)
    body: str = Field(max_length=60_000)
    comments: int = 0
    accept_heads: list[str] = []
    #: The review event. A free string ON PURPOSE: the schema does not decide what is allowed, the
    #: policy engine does (R-REVIEW-EVENT denies anything but COMMENT), the handler refuses again, and
    #: the GitHub forge can only ever send COMMENT. Three layers, each tested on its own.
    event: str = Field(default="COMMENT", min_length=1, max_length=32)


class SubmitReviewResult(BaseModel):
    model_config = _FORBID

    review_id: str
    state: str = "SUBMITTED"
    comments: int = 0


class DiscardReviewArgs(BaseModel):
    """Withdraw a PENDING review this run staged. Only R-DISCARD can allow it, and only for its own."""

    model_config = _FORBID

    review_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="", max_length=64)


class DiscardReviewResult(BaseModel):
    model_config = _FORBID

    review_id: str
    discarded: bool = True


__all__ = [
    "SHA_RE",
    "DiscardReviewArgs",
    "DiscardReviewResult",
    "EmptyResult",
    "GetCIStateArgs",
    "GetCIStateResult",
    "GetDiffArgs",
    "GetDiffResult",
    "GetPRArgs",
    "GetPRResult",
    "NoArgs",
    "ScreenTextArgs",
    "ScreenTextResult",
]
