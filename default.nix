{ pkgs ? import <nixpkgs> {} }:

let
  locked = (builtins.fromJSON (builtins.readFile ./flake.lock)).nodes.nixpkgs.locked;
  pinnedSrc = builtins.fetchTarball {
    url = "https://github.com/NixOS/nixpkgs/archive/${locked.rev}.tar.gz";
    sha256 = locked.narHash;
  };
  inherit (pkgs.stdenv.hostPlatform) system;
  pinnedPkgs = import pinnedSrc { inherit system; };
  python3Packages = pinnedPkgs.python3Packages;
  inherit (pinnedPkgs) lib;

  # Use the CVE-2025-27516 fix without rebuilding unrelated packages that
  # depend on Jinja2 through documentation and test inputs in nixpkgs.
  jinja316 = python3Packages.jinja2.overridePythonAttrs (_: rec {
    version = "3.1.6";
    src = pinnedPkgs.fetchPypi {
      pname = "jinja2";
      inherit version;
      hash = "sha256-ATf7BZkNNfEnWlh+mu5tVtqCH8g0kaD7g4GDvkP2bW0=";
    };
  });
  ansibleFilters = python3Packages.jinja2-ansible-filters.override { jinja2 = jinja316; };

  copier81 = python3Packages.toPythonModule (pinnedPkgs.copier.overridePythonAttrs (old: rec {
    version = "8.1.0";
    src = pinnedPkgs.fetchFromGitHub {
      owner = "copier-org";
      repo = "copier";
      tag = "v${version}";
      hash = "sha256-JJLOfc3Rm7q8nP6muRZCBi4IuGaMJ7AkxYNp69e5If4=";
    };
    POETRY_DYNAMIC_VERSIONING_BYPASS = version;
    # Drop iteration-utilities, mkdocs-material, mkdocs-mermaid2-plugin, and
    # mkdocstrings: none is a runtime requirement of the Copier 8.1.0 wheel.
    dependencies = builtins.filter (dependency: !(builtins.elem (dependency.pname or "") [
      "iteration-utilities"
      "jinja2"
      "jinja2-ansible-filters"
      "mkdocs-material"
      "mkdocs-mermaid2-plugin"
      "mkdocstrings"
      "pydantic"
    ])) old.dependencies ++ [ jinja316 ansibleFilters python3Packages.pydantic_1 ];
  }));

  runtimeTools = with pinnedPkgs; [
    awscli2
    argocd
    bashInteractive
    python3Packages.black
    coreutils
    copier81
    docker
    envsubst
    git
    go-task
    gnumake
    python3Packages.isort
    jq
    kind
    kubectl
    kubernetes-helm
    kubeseal
    nodejs
    opentofu
    python3Packages.python
    ruff
    talosctl
    tilt
    uv
  ];

  packageJson = builtins.fromJSON (builtins.readFile ./package.json);
  maintainers = {
    sixfeetup = {
      name = "Six Feet Up";
      email = "info@sixfeetup.com";
    };
  };
in
python3Packages.buildPythonApplication {
  pname = "scaf";
  inherit (packageJson) version;
  pyproject = true;

  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./LICENSE
      ./README.md
      ./install.sh
      ./pyproject.toml
      ./requirements-runtime.in
      ./scaf
      (lib.fileset.fileFilter (file: file.hasExt "py") ./src)
      (lib.fileset.fileFilter (file: file.hasExt "py") ./tests)
    ];
  };

  build-system = [ python3Packages.setuptools ];
  # Mirrors the runtime dependencies from requirements-runtime.in.
  dependencies = with python3Packages; [
    copier81
    pathspec
    plumbum
    questionary
    prompt-toolkit
    jinja316
    packaging
    pyyaml
    pyyaml-include
    semantic-version
    black
    isort
  ];
  # Test Scaf against pinned nixpkgs's packaging 24.2 instead of rebuilding
  # the Python bootstrap set for the upstream wheel's packaging==25.0 pin.
  pythonRelaxDeps = [ "packaging" ];
  makeWrapperArgs = [ "--prefix PATH : ${lib.makeBinPath runtimeTools}" ];

  doCheck = true;
  nativeCheckInputs = [ pinnedPkgs.git pinnedPkgs.shellcheck python3Packages.pytest ];
  pythonImportsCheck = [ "scaf_cli.cli" "copier" "yamlinclude" ];
  installCheckPhase = ''
    runHook preInstallCheck
    shellcheck scaf install.sh
    "$out/bin/scaf" --version

    # Copier task tests resolve the formatter executables in sysconfig's scripts directory.
    ${python3Packages.python.interpreter} -m venv --without-pip "$TMPDIR/scaf-check"
    ln -s ${python3Packages.black}/bin/black ${python3Packages.isort}/bin/isort "$TMPDIR/scaf-check/bin/"
    PYTHONPATH="$out/${python3Packages.python.sitePackages}:$PYTHONPATH" \
      "$TMPDIR/scaf-check/bin/python" -m pytest -q
    runHook postInstallCheck
  '';

  meta = with lib; {
    description = "scaf is a template manager that simplifies bootstrapping and updating projects";
    homepage = "https://github.com/sixfeetup/scaf";
    license = licenses.mit;
    maintainers = [ maintainers.sixfeetup ];
    mainProgram = "scaf";
  };
}
