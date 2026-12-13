.PHONY: check help install lint format fix typecheck test build clean
.DEFAULT_GOAL := check

# Everything, in order, stopping at the first failure and naming it: what CI would run.
check:
	@$(MAKE) --no-print-directory lint || { echo "make check: lint failed"; exit 1; }
	@uv run ruff format --check || { echo "make check: format failed (run make fix)"; exit 1; }
	@$(MAKE) --no-print-directory typecheck || { echo "make check: typecheck failed"; exit 1; }
	@$(MAKE) --no-print-directory test || { echo "make check: test failed"; exit 1; }
	@echo "make check: lint, format, typecheck and test passed"

# This list: each target and what it does.
help:
	@awk '/^# / { text = substr($$0, 3); next } /^[a-z-]+:/ && text { sub(/:.*/, "", $$1); printf "  make %-10s %s\n", $$1, text } { text = "" }' $(MAKEFILE_LIST)

# Install hrns and its development tools into .venv.
install:
	uv sync

# Ruff's lint rules, security included (pyproject.toml).
lint:
	uv run ruff check

# Lay out the code the one way ruff formats it. Changes files.
format:
	uv run ruff format

# Apply ruff's safe fixes, then format. Never --unsafe-fixes.
fix:
	uv run ruff check --fix
	uv run ruff format

# pyright: hrns/ strict, tests/ basic (pyproject.toml).
typecheck:
	PYRIGHT_PYTHON_IGNORE_WARNINGS=1 uv run pyright

# The test suite.
test:
	uv run pytest

# A wheel and an sdist in dist/, then the wheel installed in a fresh venv: both commands start and the briefs ship.
build:
	rm -rf dist
	uv build
	@venv=$$(mktemp -d) && trap 'rm -rf "$$venv"' EXIT && \
	uv venv -q "$$venv" && uv pip install -q --python "$$venv/bin/python" dist/*.whl && \
	cd "$$venv" && \
	"$$venv/bin/hrns" --help >/dev/null && "$$venv/bin/hrnsd" --help >/dev/null && \
	"$$venv/bin/python" -m hrns.server --help >/dev/null && \
	"$$venv/bin/python" -c "from pathlib import Path; import hrns; p = Path(hrns.__file__).parent; \
	b = p / 'briefs'; assert (b / 'lead.md').is_file() and any(b.glob('variants/*/*.md')); \
	assert (p / 'backends' / 'pi_hook.ts').is_file()" && \
	echo "make build: the wheel installs; hrns and hrnsd start; the briefs ship"

# What uv build and the tools leave behind. Never .venv, bench/ results or the PRD runs in build/.
clean:
	@for path in dist build/lib build/bdist.* *.egg-info .ruff_cache .pytest_cache $$(find . -name __pycache__ -not -path './.venv/*'); do \
		if [ -e "$$path" ]; then echo "removing $$path"; rm -rf "$$path"; fi; \
	done
