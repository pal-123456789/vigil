"""Input/output models for the tools (MOD-00 §4).

Every tool declares its argument model explicitly. The dispatcher validates with
``model_validate(args, strict=True)`` and turns a mismatch into a DENY (``R-SCHEMA``) before the
policy engine is even consulted, so an argument that does not fit the declared shape can never
reach a handler.
"""

from __future__ import annotations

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


__all__ = [
    "SHA_RE",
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
