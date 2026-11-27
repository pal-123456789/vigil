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
	uv run pytest -q

.PHONY: test-all
test-all: ## everything except live/stranger
	uv run pytest -q -m "not live and not stranger"

.PHONY: docs-check
docs-check: ## verify the numbers in the docs match the code
	uv run python scripts/docs_check.py

.PHONY: gate
gate: lint type test docs-check ## everything CI runs
