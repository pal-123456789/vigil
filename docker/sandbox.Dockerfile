# The sandbox image (MOD-08 §6.6).
#
# WHY THIS IMAGE HAS ITS OWN DEPENDENCIES
# A bind-mounted host virtualenv does NOT work inside a container: a WSL venv's shebangs are
# absolute paths into /mnt/..., so the interpreter is missing and every test dies with
# "No module named pytest". This was measured before kickoff. The image therefore installs its own
# pinned set, and the workspace is mounted read-only at /w with PYTHONPATH pointing at it.
#
# WHY EVERY VERSION IS PINNED
# The sandbox is what makes "proven green" mean anything. A floating dependency would let the box
# that proved a patch differ from the box that ran it.

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

# Deterministic, no .pyc noise, no pip cache, and no bytecode in the read-only mount.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/w/src

# The tools a run needs: pytest and its timeout plugin for the test run, ruff for the lint analyzer,
# bandit for the security analyzer, and hypothesis because the project's own tests use it.
# Versions match dependency-groups in pyproject.toml.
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
