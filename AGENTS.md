# AGENTS.md

This project uses Python and shell scripts.

## Commands

Use uv with Python 3.12 from the repository root, as described in
[CONTRIBUTING.md](CONTRIBUTING.md). If a Nix shell exports `PYTHONPATH`, unset it
before running the uv commands.

- **Setup:** `uv sync --extra test --group dev`
- **Testing:** `uv run pytest -q`; for focused tests, see CONTRIBUTING.md.
- **Linting:** `uv run ruff check .`
- **Formatting:** `uv run black .` and `uv run isort .`
- **Security:** `uv run bandit -r .`
- **Shell linting:** `shellcheck scaf install.sh`
- **Packaging:** `uv build`
- **Pre-commit:** `uv run pre-commit run --all-files`

The `test-scaf.sh` script tests Copier templates, not the Scaf CLI.

## Code Style

- **Formatting:** Follows `black` and `isort` conventions.
- **Linting:** Adheres to `ruff` rules, with `E501` (line too long) ignored.
- **Imports:** Sorted with `isort` using the `black` profile.
- **Naming:** Use `snake_case` for variables and functions.
- **Error Handling:** Check command exit codes in shell scripts.
- **Types:** No type checking is configured.
