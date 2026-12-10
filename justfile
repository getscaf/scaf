# Development tasks for the Scaf CLI. Run `just` to list them.

# A Nix shell can export PYTHONPATH, which would leak into the uv environment.
unexport PYTHONPATH

default:
    @just --list

# Install the project and its test and development dependencies.
setup:
    uv sync --extra test --group dev

# Run the test suite. Pass pytest arguments to narrow it, e.g. `just test tests/unit`.
test *args: setup
    uv run pytest -q {{args}}

# Run every pre-commit hook (formatting, linting, security) and ShellCheck.
lint: setup
    uv run pre-commit run --all-files
    shellcheck scaf install.sh

# Build the sdist and wheel.
build:
    uv build

# Run every check required before a commit is pushed.
check: test lint build
