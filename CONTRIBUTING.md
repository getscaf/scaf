# Contributing to scaf

### Nix Flake

scaf provides a Nix Flake to install all the required packages for development.
The Nix Flake ensures all developers are using the same versions of all packages
to develop on Scaf in an isolated environment.

Follow the instructions to install
[Nix](https://nixos.org/download/#download-nix) for your OS.

1. Ensure you have a recent version of Nix installed:

Nix Flakes are available in recent versions of Nix. You can check your Nix
version using:

```sh
nix --version
```

If you need to install or update Nix, you can follow the instructions on the Nix
installation page.

2. Enable experimental features:

You need to enable the experimental features in your Nix configuration. To do
this, add the following lines to your ~/.config/nix/nix.conf file. If the file
doesn't exist, you can create it:

```ini
experimental-features = nix-command flakes
```

3. Using Nix Flakes:

Once you have enabled the experimental features, you can use Nix Flakes with the
nix command. For example:

```sh
nix flake show
```

This command will display information about the flake in the current directory
if you have a flake.nix file.

Finally, install [Direnv](https://direnv.net/) and run `direnv allow`. The
direnv configuration in `.envrc` will use the flake to install the required
packages.

### Testing

Use uv with Python 3.12 from the repository root and run checks through
[`just`](https://just.systems/) (included in the Nix shell). The `justfile`
runs tests in the project virtual environment, so they use the pinned Copier
8.1.0 rather than a system Copier, and it ignores any `PYTHONPATH` that a Nix
shell exports.

```sh
just check                                   # everything CI runs
just test                                    # full test suite
just test tests/unit                         # focused tests
just lint                                    # pre-commit hooks and ShellCheck
```

Keep Git/Copier tests offline: make repositories, refs and commits in `tmp_path`
with the helpers in `tests/support/`. Use `isolate_git_config` to ignore the host
Git configuration and allow only the `file` transport. Do not clone public
repositories, write to a user's home, or run real installer/maintenance
subprocesses against their tool environments. Use a temporary HOME and stub
external downloads and tool installs when testing the installer.

The separate `./test-scaf.sh` script tests Copier templates, not the Scaf CLI.
Run `uv run ./test-scaf.sh -h` for its usage instructions:

```shell
Usage: ./test-scaf.sh -t <template_folder> [-o <output_folder>] [-d <test_data>] [-h]
  -t <template_folder> Required: Specify the source folder for the template
  -o <output_folder>   Optional: Specify the output folder (default is /tmp/scaf-test)
  -d <test_data>       Optional: Specify a preset answers data file
  -h                   Show this help message
```
