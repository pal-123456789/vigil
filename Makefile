SHELL := bash
.DEFAULT_GOAL := help

VIGIL := uv run --frozen

.PHONY: help
help: ## show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'

.PHONY: sync
sync: ## install the locked environment
	uv sync --frozen

.PHONY: lint
lint: ## ruff format + check
	uv run ruff format --check src tests
	uv run ruff check src tests

.PHONY: type
type: ## mypy --strict on the core modules
	uv run mypy

.PHONY: test
test: ## offline suite (no keys, no Docker, < 60 s)
	uv run pytest -q -m "not docker"

.PHONY: test-all
test-all: ## everything except live/stranger
	uv run pytest -q -m "not live and not stranger"

.PHONY: docs-check
docs-check: ## verify the numbers in the docs match the code (never writes)

claims-check:
	uv run --quiet python scripts/check_site_claims.py
	uv run python scripts/docs_check.py

.PHONY: docs-fix
docs-fix: ## update the generated numbers in the docs
	uv run python scripts/docs_check.py --fix

.PHONY: gate
gate: lint type test fixtures-check docs-check claims-check ## everything CI runs (no Docker needed)

.PHONY: sandbox-image
sandbox-image: ## build the hardened sandbox image
	docker build -f docker/sandbox.Dockerfile -t vigil/sandbox-py:0.1 .

.PHONY: sandbox-check
sandbox-check: ## prove the hardened sandbox really isolates (needs the image)
	uv run pytest tests/sandbox -q -m docker

.PHONY: judge
judge: ## the whole judge path: one command, a verdict, and evidence/ to back it
	bash scripts/judge.sh

.PHONY: eval eval-quick
eval: ## the full evaluation with the ablation table, into EVAL-results.md
	uv run vigil eval --out EVAL-results.md

eval-quick: ## the evaluation without ablations (about a second)
	uv run vigil eval --no-ablations

.PHONY: fixtures-check
fixtures-check: ## verify every fixture's labels against what the analyzers actually detect
	uv run python scripts/check_fixtures.py
