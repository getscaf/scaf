# AGENTS.md

This project uses Python and shell scripts.

## Commands

Run checks through `just` from the repository root. The `justfile` is the single
list of project checks; CI runs `just check`.

- **All checks:** `just check` (run before pushing)
- **Setup:** `just setup`
- **Tests:** `just test`, or `just test <pytest args>` for focused runs
- **Formatting, linting and security:** `just lint`, which runs the pre-commit
  hooks and ShellCheck

The `test-scaf.sh` script tests Copier templates, not the Scaf CLI.

## Code Style

- **Formatting:** Follows `black` and `isort` conventions.
- **Linting:** Adheres to `ruff` rules, with `E501` (line too long) ignored.
- **Imports:** Sorted with `isort` using the `black` profile.
- **Naming:** Use `snake_case` for variables and functions.
- **Error Handling:** Check command exit codes in shell scripts.
- **Types:** No type checking is configured.
