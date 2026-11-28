# The sandbox image (MOD-08 §6.6).
#
# WHY THIS IMAGE HAS ITS OWN DEPENDENCIES
# A bind-mounted host virtualenv does NOT work inside a container: a WSL venv's shebangs are
# absolute paths into /mnt/..., so the container sees no interpreter and every test dies with
# "No module named pytest". This was measured before kickoff. The image therefore installs its own
# pinned set, and the workspace is mounted read-only at /w with PYTHONPATH pointing at it.
#
# WHY THE *RUNTIME* DEPENDENCIES ARE HERE TOO
# The sandbox has --network none, so it can never install anything at run time. That means every
# dependency a test needs must be BAKED IN. Installing only the test tooling produced exactly the
# failure this comment exists to prevent: pytest ran, then died with "No module named pydantic" on
# the first import. The list below mirrors `dependencies` in pyproject.toml, which is the contract.
#
# WHY EVERY VERSION IS PINNED
# The sandbox is what makes "proven green" mean anything. A floating dependency would let the box
# that proved a patch differ from the box that runs it.

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

# Deterministic, no .pyc noise, no pip cache, and no bytecode in the read-only mount.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/w/src

# 1. the project's RUNTIME dependencies (mirrors pyproject.toml `dependencies`)
RUN pip install --quiet \
      pydantic==2.14.3 \
      httpx==0.28.1 \
      fastapi \
      uvicorn \
      sse-starlette \
      rich \
      typer \
      cryptography \
      PyJWT \
      pathspec \
      pypdf \
      defusedxml

# 2. the test and analysis tooling a run needs
RUN pip install --quiet \
      pytest==9.2.0 \
      pytest-asyncio==1.5.0 \
      pytest-timeout==2.4.0 \
      hypothesis==6.170.15 \
      ruff==0.17.5 \
      bandit==1.9.1

# Run as the same uid the container is told to use, so a workspace file written inside the box is
# owned by the caller rather than by root.
RUN useradd --create-home --uid 1000 --shell /bin/bash sandbox

WORKDIR /w
USER 1000:1000

# No ENTRYPOINT and no default CMD: every invocation names its own argv, which keeps the image from
# hiding a command a reader cannot see.
