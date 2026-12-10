#!/usr/bin/env bash
set -euo pipefail

BRANCH="${SCAF_SCRIPT_BRANCH:-main}"
PREFERRED_BIN_FOLDER="${PREFERRED_BIN_FOLDER:-${HOME:-}/.local/bin}"
DESTINATION="$PREFERRED_BIN_FOLDER/scaf"

# Use "name>=version" or just "name" if no version is required.
dependencies=(bash 'curl>=7.8.0' 'make>=3.8' 'python3>=3.10' 'docker>=19.0' 'git>=2.30' 'rsync>=3.2.0')

debug() {
    if [ -n "${DEBUG:-}" ]; then
        printf '%s\n' "$1"
    fi
    return 0
}

ensure_bin_folder() {
  if [ -z "${HOME:-}" ]; then
      printf '%s\n' 'HOME must be set before installing Scaf.' >&2
      exit 1
  fi
  if [ ! -d "$PREFERRED_BIN_FOLDER" ]; then
      echo "Creating $PREFERRED_BIN_FOLDER..."
      mkdir -p -- "$PREFERRED_BIN_FOLDER"
  fi
  if [ ! -w "$PREFERRED_BIN_FOLDER" ]; then
      echo "You don't have write permission to $PREFERRED_BIN_FOLDER."
      echo "Please run the script as a user who has write permission to $PREFERRED_BIN_FOLDER"
      echo "Or set PREFERRED_BIN_FOLDER to a writable directory."
      exit 1
  fi

  if [[ ":${PATH:-}:" != *":$PREFERRED_BIN_FOLDER:"* ]]; then
      echo "Your PATH is missing $PREFERRED_BIN_FOLDER."
      echo "Please add the following line to your shell profile file (e.g. ~/.bashrc, ~/.zshrc, etc.)"
      echo "export PATH=\$PATH:$PREFERRED_BIN_FOLDER"
      echo "Or you can set PREFERRED_BIN_FOLDER to a writable directory that is already in your PATH."
      exit 1
  fi
}

command_exists() {
    command -v "$1" > /dev/null 2>&1
}

version_compare() {
    installed="$1"
    required="$2"

    installed_parts=$(printf '%s\n' "$installed" | tr '.' ' ')
    required_parts=$(printf '%s\n' "$required" | tr '.' ' ')

    i=1
    for req in $required_parts; do
        inst=$(printf '%s\n' "$installed_parts" | cut -d' ' -f "$i")
        if [ "${inst:-0}" -lt "$req" ]; then
            return 1
        elif [ "${inst:-0}" -gt "$req" ]; then
            return 0
        fi
        i=$((i + 1))
    done

    return 0
}

check_top_level_dependencies() {
    local missing="" dep name version detected_version
    for dep in "${dependencies[@]}"; do
        name=${dep%%>=*}
        version=${dep#*>=}

        if ! command_exists "$name"; then
            missing="$missing
$name"
        elif [ "$version" != "$dep" ]; then
            detected_version=$("$name" --version 2>/dev/null | grep -oE '[0-9]+(\.[0-9]+)+' | head -n 1 || true)
            if [ -z "$detected_version" ] || ! version_compare "$detected_version" "$version"; then
                missing="$missing
$name>=$version but found $detected_version"
            fi
        fi
    done

    if [ -z "$missing" ]; then
        echo "All top-level dependencies are installed and meet the required versions."
        return 0
    fi

    echo "The following dependencies are missing or do not meet the required versions:"
    printf '%s\n' "$missing"

    os=$(uname -s 2>/dev/null || echo "Unknown")
    if [ "$os" = "Linux" ] && [ -f /proc/version ] && grep -qi microsoft /proc/version; then
        os="WSL"
    elif [ "$os" = "Unknown" ] && [ "${OSTYPE#msys}" != "$OSTYPE" ]; then
        os="Windows"
    fi

    # TODO: I wonder if we should look for nix, brew, apt-get, yum, etc. and provide instructions
    #       for those rather then strictly by OS.

    # Process $missing line by line instead of word by word.
    printf '%s\n' "$missing" | while IFS= read -r dep; do
        [ -z "$dep" ] && continue  # Skip empty lines.
        case $dep in
            bash*)
                echo "Please install bash:"
                echo "  - Ubuntu/Debian: sudo apt-get update && sudo apt-get install bash"
                echo "  - CentOS/Fedora: sudo yum install bash"
                echo "  - macOS: brew install bash"
                ;;
            curl*)
                echo "Please install curl:"
                echo "  - Ubuntu/Debian: sudo apt-get update && sudo apt-get install --only-upgrade curl"
                echo "  - CentOS/Fedora: sudo yum install curl || sudo yum upgrade curl"
                echo "  - macOS: brew install curl || brew upgrade curl"
                echo "  - Windows: Download from https://curl.se/windows/"
                ;;
            make*)
                echo "Please install make:"
                echo "  - Ubuntu/Debian: sudo apt-get update && sudo apt-get install --only-upgrade make"
                echo "  - CentOS/Fedora: sudo yum install make || sudo yum upgrade make"
                echo "  - macOS: xcode-select --install"
                echo "    or: brew install make"
                echo "  - Windows: Install MinGW or use WSL"
                ;;
            python3*)
                echo "Please install python3:"
                echo "  - Ubuntu/Debian: sudo apt-get update && sudo apt-get install --only-upgrade python3"
                echo "  - CentOS/Fedora: sudo yum install python3 || sudo yum upgrade python3"
                echo "  - macOS: brew install python || brew upgrade python"
                echo "  - Windows: Download from https://www.python.org/downloads/windows/"
                ;;
            rsync*)
                echo "Please install rsync:"
                echo "  - Ubuntu/Debian: sudo apt-get update && sudo apt-get install --only-upgrade rsync"
                echo "  - CentOS/Fedora: sudo yum install rsync || sudo yum upgrade rsync"
                echo "  - macOS: brew install rsync || brew upgrade rsync"
                echo "  - Windows: Can be obtained from https://www.itefix.net/cwrsync"
                echo "    or: Install WSL and usesudo apt-get install rsync"
                ;;
            docker*)
                case $os in
                    "Darwin")
                        echo "Please install Docker Desktop for macOS:"
                        echo "Download from https://www.docker.com/products/docker-desktop"
                        ;;
                    "Linux")
                        echo "Please install Docker:"
                        echo "Ubuntu: sudo apt-get update && sudo apt-get install docker.io"
                        echo "CentOS: sudo yum install -y docker && sudo systemctl start docker"
                        ;;
                    "Windows"|"WSL")
                        echo "Please install Docker Desktop for Windows:"
                        echo "Download from https://docs.docker.com/desktop/install/windows-install/"
                        ;;
                    *)
                        echo "Please install Docker. Visit https://docs.docker.com/engine/install/ for instructions."
                        ;;
                esac
                ;;
            *)
                echo "Please install $dep."
                ;;
        esac
        echo
    done
    exit 1
}

check_git_config() {
    if ! git config --get user.name > /dev/null 2>&1; then
        echo "Git user.name is not set. Please run:"
        echo "  git config --global user.name \"Your Name\""
        exit 1
    fi

    if ! git config --get user.email > /dev/null 2>&1; then
        echo "Git user.email is not set. Please run:"
        echo "  git config --global user.email \"your@email.com\""
        exit 1
    fi
}

detect_os_and_arch() {
    os=$(uname -s)
    arch=$(uname -m)

    case "$os" in
        Linux*)
            case "$arch" in
                x86_64) os_arch="linux-amd64" ;;
                aarch64) os_arch="linux-arm64" ;;
                *)      os_arch="linux-unknown" ;;
            esac
            ;;
        Darwin*)
            case "$arch" in
                x86_64) os_arch="darwin-amd64" ;;
                arm64)  os_arch="darwin-arm64" ;;
                *)      os_arch="darwin-unknown" ;;
            esac
            ;;
        *)
            os_arch="unknown"
            ;;
    esac
    printf '%s\n' "$os_arch"
}

move_to_bin_folder() {
    echo "Moving $1 to $PREFERRED_BIN_FOLDER..."
    mv -- "$1" "$PREFERRED_BIN_FOLDER/"
}

install_kubectl() {
    echo "Installing kubectl..."
    os_arch=$(detect_os_and_arch)

    case $os_arch in
        "linux-amd64"|"darwin-amd64"|"darwin-arm64"|"linux-arm64")
            os=${os_arch%-*}
            arch=${os_arch#*-}
            version=$(curl --fail --show-error --location --silent https://dl.k8s.io/release/stable.txt)
            url="https://dl.k8s.io/release/${version}/bin/${os}/${arch}/kubectl"
            curl --fail --show-error --location --output "$TEMP_DIR/kubectl" "$url"
            chmod +x "$TEMP_DIR/kubectl"
            move_to_bin_folder "$TEMP_DIR/kubectl"
            ;;
        *)
            echo "Unsupported OS or architecture: $os_arch"
            exit 1
            ;;
    esac
    kubectl version --client
}

install_kind() {
    echo "Installing kind..."
    os_arch=$(detect_os_and_arch)

    case $os_arch in
        "linux-amd64"|"darwin-amd64"|"darwin-arm64"|"linux-arm64"|"windows-amd64")
        curl --fail --show-error --location --output "$TEMP_DIR/kind" "https://kind.sigs.k8s.io/dl/v0.23.0/kind-$os_arch"
        chmod +x "$TEMP_DIR/kind"
        move_to_bin_folder "$TEMP_DIR/kind"
        ;;
    *)
        echo "Unsupported OS or architecture: $os_arch"
        exit 1
        ;;
    esac
    kind version
}

install_tilt() {
    echo "Installing tilt..."
    curl --fail --show-error --location --silent https://raw.githubusercontent.com/tilt-dev/tilt/master/scripts/install.sh | bash
    tilt version
}

install_uv() {
    echo "Installing uv..."
    curl --fail --show-error --location --silent https://astral.sh/uv/install.sh | sh
    if command_exists uv; then
        echo "🎉 uv installed successfully 🎉"
        uv --version
    else
        echo "🧨 Failed to install uv. 🧨"
        exit 1
    fi
}

install_scaf() {
    UV_TOOL_BIN_DIR="$PREFERRED_BIN_FOLDER" uv tool install --force "git+https://github.com/sixfeetup/scaf.git@${BRANCH}"
    if [ ! -x "$DESTINATION" ]; then
        printf '%s\n' "Scaf was not installed at $DESTINATION." >&2
        exit 1
    fi
    echo "🎉 scaf installed successfully at $DESTINATION 🎉"
}

# Start the installation process
echo "Installing scaf from Git ref $BRANCH..."
debug "Ensuring bin folder exists"
ensure_bin_folder
debug "Checking top level dependencies"
check_top_level_dependencies
debug "Checking Git Config"
check_git_config

TEMP_DIR=$(mktemp -d 2>/dev/null || mktemp -d -t 'tmp') || {
    printf '%s\n' "Failed to create a temporary directory." >&2
    exit 1
}
trap 'rm -rf -- "$TEMP_DIR"' EXIT

for tool in kubectl kind tilt uv; do
    if ! command_exists "$tool"; then
        echo "$tool is not installed."
        "install_$tool"
    else
        debug "$tool is already installed."
    fi
done

install_scaf
