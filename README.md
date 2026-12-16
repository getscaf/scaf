<p align="center">
  <img src="scaf-logo.png" width="250px">
</p>

Scaf creates projects from Copier templates. Scaf Compose can combine a parent
and multiple child templates into one project and safely update the files it
manages.

## Installation

Installation is supported on Linux and macOS:

```
curl -sSL https://raw.githubusercontent.com/sixfeetup/scaf/main/install.sh | bash
```

Before installing, ensure these dependencies are available:

- Bash
- curl >= 7.8.0
- make >= 3.8
- Python 3 >= 3.10
- Docker >= 19.0 (must be running for templates that use Docker)
- Git >= 2.30
- rsync >= 3.2.0

The rsync included with macOS may not meet the required version. Install a newer
version with `brew install rsync`. The installer reports missing or outdated
dependencies with installation instructions and stops until they are resolved.

The script installs kubectl, kind, Tilt and uv if they are missing, then
installs Scaf as a `uv tool` application. It installs from `main` by default;
set `SCAF_SCRIPT_BRANCH` to select a different Git ref. The `scaf` executable
is installed to `${PREFERRED_BIN_FOLDER:-$HOME/.local/bin}`, which must be
writable and on your `PATH`.

### Nix

If you are a Nix user, you can install `scaf` using the following commands.

#### Permanent Installation

To install `scaf` into your user profile so it is available in all your shell sessions, run:

```bash
nix-env -if https://github.com/sixfeetup/scaf/archive/v1.26.2.zip
```

#### Temporary Shell

To use `scaf` in a temporary shell session without modifying your user profile, run:

```bash
nix-shell -p "(with import <nixpkgs> {}; callPackage (builtins.fetchTarball https://github.com/sixfeetup/scaf/archive/v1.26.2.zip) {})"
```

## Commands

```text
scaf create <parent-repo> <destination> [--vcs-ref <ref>] [--answers-file <path>] [--defaults]
scaf preview <parent-repo> [--vcs-ref <ref>] [--answers-file <path>] [--defaults]
scaf validate <parent-repo-or-path> [--offline]
scaf update [--vcs-ref <ref>]
scaf status
```

- `create` requires an explicit destination that does not already exist. For
  example, `scaf create ./parent-template ./my-app --defaults` uses the local
  template and saves the project in `./my-app`. Relative paths are relative to
  the working directory. `--answers-file` supplies a YAML mapping of answers;
  `--defaults` uses defaults instead of prompting. `--vcs-ref` accepts a branch,
  tag or commit; by default Scaf selects the highest release tag that Copier
  recognizes, or `HEAD` if there is none.
- `preview` renders a Compose graph in temporary space to report ownership and
  conflicts without writing a project or running tasks. It exits 0 when it
  successfully produces the report, even if the report lists ownership conflicts.
- `validate` checks local parent directories as they are on disk, including
  uncommitted changes, and checks Git URLs at the highest release tag or `HEAD`
  if there is none. It does not render; `--offline` accepts only local paths
  and skips child checks.
- Run `update` and `status` from a composed project root. `update` renders and
  reconciles the whole graph. Without rendering, `status` shows locked sources,
  managed-file counts by owner, locally changed or missing managed paths, and
  counts of excluded and suppressed child output files from the last successful
  create or update.
  `status` takes an exclusive lock, creating `.scaf/scaf.lock` if needed, and
  may recover or clean up an existing transaction journal before reporting.

`git+<path>` and `file://` locators are Git URLs: Scaf uses committed history
(by default the highest release tag, or `HEAD` if there is none), and their
`scaf.yaml` cannot use relative child paths.

A valid root `scaf.yaml` selects Compose mode. An invalid manifest is an error.
If there is no manifest, `create` uses trusted Copier directly at the
requested destination. That fallback supports local non-Git templates, bare Git
repositories, and Git bundles. It retains Copier's native answers file and does
not create Compose state.

Scaf installs and runs Copier 8.1.0 for both Compose and the single-template
fallback, because Compose depends on Copier 8.1.0 internals. Templates that set
`_min_copier_version` above 8.1.0, or that rely on Copier 9 features, do not
run with Scaf. Earlier Scaf launchers used whichever Copier was installed, so
such templates may have worked before.

For templates that use Docker, such as the Six Feet Up Full Stack Template,
start Docker Desktop or your Docker-compatible runtime before creating a project.
See [Docker troubleshooting](#docker-is-unavailable-during-project-creation)
if Docker is unavailable.

**Only use templates you trust.** Compose graph rendering and the single-
template fallback enable Copier's trusted mode: template extensions execute
with your permissions, and tasks are not sandboxed. Online `validate` can load
extensions. Only `create` runs parent tasks, and Compose never runs child tasks.
Task output goes straight to your terminal unfiltered, and a failing shell can
echo the rendered command. In single-template mode, Copier's native task
progress also prints rendered arguments. Do not put secret answers in task
commands or arguments; pass them through files or environment variables.

Exclusive Compose create requires a local filesystem that supports no-replace
`rename` of directories. If interrupted, it can leave a sibling directory named
`.<destination-name>.scaf-*`. It is safe to remove that directory after no Scaf
process is using it. If Scaf cannot remove staging after a failure, it reports
the original error and prints the staging path; remove it manually.

## Writing a Compose template

The parent has `copier.yaml` and `scaf.yaml` at its root. The parent's
`copier.yaml` sets `_subdirectory: template` and owns all interactive questions.
The `template/` directory can be omitted if there are no parent-rendered files.
Its `scaf.yaml` declares child repositories and refs, maps answers to
child questions, classifies child outputs and declares compose rules. A child
must resolve all its questions from mapped answers and its own defaults.
The parent and children must resolve to Git commits; Compose repositories
specified by plain local paths must be clean. Nested Compose graphs are not
supported in v1.

A child file can be **excluded** from composition, **suppressed** from automatic
output while remaining available to compose rules, or exposed as text to the
parent through its **context** allowlist. Each output path has exactly one
owner. Single, non-overlapping candidates can pass through; overlaps require an
explicit `render`, `concat` or `prefer` rule. See the
[Compose design and worked example](docs/specs/2026-08-19-scaf-compose-design.md)
for the manifest schema and examples.

Parent tasks run once in the staged project during `create` and must not write
outside staging or change `.scaf/`. Scaf cannot roll back external writes.
Generate managed files through `template/`: files created by tasks are unmanaged,
and changes tasks make to managed output show up as local edits.

## State and update limits

Scaf owns `.scaf/`. It records the effective manifest and requested refs,
resolved commits, non-secret parent and child answers, and managed file owners,
content hashes and modes. Do not edit this metadata by hand. Transaction
journals make interrupted updates recoverable by Scaf. If a managed file's
bytes or exact permissions match neither the journal's before nor after
snapshot, recovery stops and keeps the journal rather than overwriting it.

Use `scaf update`, not `copier update`, for Compose projects. Scaf preserves
local edits when the template hasn't changed those files, refuses incompatible
changes or overwrites of unmanaged files, and does not attempt a text merge.
A directory case rename requires filesystem support for no-replace directory
renames, and any case rename that would delete or replace a hard-linked managed
file is blocked.
A branch may advance and an omitted ref may select a newer release (or follow
`HEAD` when there are no releases). A moved or missing locked tag is an error;
explicit commits do not move. Use `--vcs-ref` to change the requested parent
ref; that change is recorded only at commit. If journal cleanup fails after
commit, `update` can exit 2 even though the new files and state are already
committed. There are no per-child updates, parent update tasks, or `eject`
command in v1.

## Legacy usage

```bash
scaf my-app
scaf my-app https://github.com/sixfeetup/scaf-fullstack-template.git
scaf my-app --defaults --vcs-ref main https://github.com/sixfeetup/scaf-aws-lambda-app-template.git
```

The first argument becomes the destination and is also supplied as
`is_project_slug` with hyphens converted to underscores. With no template locator,
Scaf offers the Full Stack and AWS Lambda App templates. Normalized legacy
failures exit with code 2 (previously 1).

If `create` reports `Author identity unknown` while inspecting a dirty local
`HEAD`, set `git config --global user.name "Your Name"` and
`git config --global user.email "you@example.com"`. Copier needs a Git identity
for the temporary commit it uses to snapshot draft changes. Compose templates
must still have clean working trees.

- `scaf --upgrade` runs `uv tool install --force "git+https://github.com/sixfeetup/scaf.git@main"`.
  When `PREFERRED_BIN_FOLDER` is set, it is passed to uv as `UV_TOOL_BIN_DIR`.
- `scaf --uninstall` checks `uv tool list` and runs `uv tool uninstall scaf` if
  Scaf is listed. It also checks `${PREFERRED_BIN_FOLDER:-$HOME/.local/bin}/scaf`
  and removes only a regular
  file whose contents exactly match a pre-uv release launcher. Scaf leaves
  symlinks, customized launchers, and other files in place and reports the path.

## Troubleshooting

### Docker is unavailable during project creation

If setup reports that Docker is required or its daemon is not reachable:

- Install Docker if the `docker` command is missing.
- On macOS, start Docker Desktop or your Docker-compatible runtime and wait
  until it is ready.
- On Linux with systemd and a system-managed Docker Engine installation, run
  `sudo systemctl start docker`.
- If Docker is already running, use `docker context ls` to check the selected
  daemon and check `DOCKER_HOST` / `DOCKER_CONTEXT` for overrides. See the
  [Docker context documentation](https://docs.docker.com/engine/manage-resources/contexts/).

Run `docker info` in the same terminal you use for `scaf` and retry once it
succeeds. See Docker's [daemon troubleshooting guide](https://docs.docker.com/engine/daemon/troubleshoot/)
for further help.

## Contributing

When working on this repository, use the committed `.envrc` file. Run
`direnv allow` to load the environment. For personal overrides, create
`.envrc.local`. Git ignores this file, and direnv loads it after the shared
configuration.

Please see [CONTRIBUTING.md](CONTRIBUTING.md) for details on how to contribute.
