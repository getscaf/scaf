"""Verbatim release bytes from `git show <tag>:scaf`; never executed by tests."""

V1_0_0 = rb"""#!/bin/bash

# Default repository URL if none is provided
DEFAULT_REPO_URL="https://github.com/sixfeetup/scaf/"

# Ensure at least one argument is provided (for project_slug)
if [ $# -lt 1 ]; then
  echo "Usage: $0 project_slug [OPTIONS] [TEMPLATE]"
  exit 1
fi

# The first argument is always the project slug
PROJECT_SLUG="$1"

# Validate the project slug
if ! [[ $PROJECT_SLUG =~ ^[a-zA-Z0-9]+$ ]]; then
    echo "Error: PROJECT_SLUG should only contain alphanumeric characters."
    exit 1
fi

# Remove the project_slug from the argument list
shift

# Assume the last argument is the template URL unless it starts with a dash
if [ $# -gt 0 ]; then
  LAST_ARG="${@: -1}"
  if [[ $LAST_ARG == -* ]]; then
    REPO_URL="$DEFAULT_REPO_URL"
    COOKIECUTTER_OPTIONS="$@"
  else
    REPO_URL="$LAST_ARG"
    # Remove the last argument (the REPO_URL) from the options
    COOKIECUTTER_OPTIONS="${@:1:$(($#-1))}"
  fi
else
  REPO_URL="$DEFAULT_REPO_URL"
  COOKIECUTTER_OPTIONS=""
fi

DOCKER_RUN_OPTIONS=""

# Check if --no-input is in COOKIECUTTER_OPTIONS
if [[ "$COOKIECUTTER_OPTIONS" != *"--no-input"* ]]; then
  DOCKER_RUN_OPTIONS="-it"
fi

echo "DOCKER_RUN_OPTIONS: $DOCKER_RUN_OPTIONS"
echo "COOKIECUTTER_OPTIONS: $COOKIECUTTER_OPTIONS"
echo "REPO_URL: $REPO_URL"

IMAGE_TAG=${IMAGE_TAG:-latest}
docker run --rm $DOCKER_RUN_OPTIONS -v "$(pwd):/home/scaf/out" \
  -e HOST_UID="$(id -u)" \
  -e HOST_GID="$(id -g)" \
  sixfeetup/scaf:$IMAGE_TAG \
  cookiecutter \
  $COOKIECUTTER_OPTIONS \
  $REPO_URL \
  project_slug="$PROJECT_SLUG"

# Check if cookiecutter was successful
if [ $? -eq 0 ]; then
    kind create cluster --name $PROJECT_SLUG
else
    echo "Failed to create project."
    exit 1
fi
"""

V1_26_2 = rb"""#!/usr/bin/env bash

# Check python is available
if ! command -v python3 &>/dev/null && ! command -v python &>/dev/null; then
    echo "Missing python3 command. Please install python3."
    exit 1;
fi

# Uninstall scaf
if [[ " $* " == *" --uninstall "* ]]; then
  PREFERRED_BIN_FOLDER="${PREFERRED_BIN_FOLDER:-$HOME/.local/bin}"
  DESTINATION="$PREFERRED_BIN_FOLDER/scaf"

  if [[ -e "$DESTINATION" ]]; then
    echo "Uninstalling Scaf..."
    rm -f "$DESTINATION"
    echo "Scaf uninstalled successfully."
  else
    echo "Scaf is not installed."
  fi
  exit 0
fi

# Upgrade scaf
if [[ " $* " == *" --upgrade "* ]]; then
  echo "Upgrading Scaf..."
  curl -sSL https://raw.githubusercontent.com/sixfeetup/scaf/main/install.sh | bash
  exit 0
fi

print_help() {
  cat << EOF
Usage: $0 project_slug [OPTIONS] [TEMPLATE]

Scaf - Project scaffolding CLI tool

Arguments:
  project_slug           The name of your new project (alphanumeric, -, _)

Options:
  --help, -h             Show this help message and exit
  --uninstall            Uninstall Scaf CLI from the system
  --upgrade              Upgrade Scaf to the latest version

Template:
  TEMPLATE               (Optional) Template source. Must be one of the following:
                          - https://github.com/sixfeetup/scaf-fullstack-template.git
                          - https://github.com/sixfeetup/scaf-aws-lambda-app-template.git
                          - Or a local path (e.g. ./my-template)
                          If omitted, you will be prompted to choose.

Advanced Copier Options:
  --defaults             Use default answers to template questions
  --vcs-ref <branch>     Use a specific Git branch/tag/commit from the template repo

Examples:
  $0 my-app
      # Creates a project named "my-app" and prompts to choose a template interactively.

  $0 my-app https://github.com/sixfeetup/scaf-fullstack-template.git
      # Creates "my-app" using the Fullstack template directly from GitHub.

  $0 my-app --defaults --vcs-ref main https://github.com/sixfeetup/scaf-aws-lambda-app-template.git
      # Creates "my-app" using the AWS Lambda template with defaults and from the 'main' branch.

  $0 my-app --defaults --vcs-ref main \$REPO_URL
      # Example with full path to CLI, using defaults and specific VCS reference.
      # REPO_URL must be one of the allowed template URLs above.

EOF
}

# Check for help flag
for arg in "$@"; do
  if [[ "$arg" == "--help" ]] || [[ "$arg" == "-h" ]]; then
    print_help
    exit 0
  fi
done

# Ensure at least one argument is provided (for project_slug)
if [ $# -lt 1 ]; then
  echo "Usage: scaf project_slug [OPTIONS] [TEMPLATE]"
  exit 1
fi

# The first argument is always the project slug
PROJECT_SLUG="$1"

# Validate the project slug
if ! [[ $PROJECT_SLUG =~ ^[a-zA-Z0-9_-]+$ ]]; then
    echo "Error: PROJECT_SLUG should only contain alphanumeric characters, underscores and hyphens."
    exit 1
fi

# Remove the project_slug from the argument list
shift
COPIER_SLUG=${PROJECT_SLUG//-/_}

# Assume the last argument is the template URL unless it starts with a dash
REPO_URL=""
COPIER_OPTIONS=()

if [ $# -gt 0 ]; then
  # Check if the last argument looks like an option (starts with -)
  if [[ ${!#} == -* ]]; then
    # All arguments are options
    COPIER_OPTIONS=("$@")
  else
    # Last argument is the repo URL, everything else are options
    REPO_URL="${!#}"
    # Copy all arguments except the last one
    for ((i=1; i<$#; i++)); do
      COPIER_OPTIONS+=("${!i}")
    done
  fi
fi

# If no repo URL was provided, ask for template selection
if [ -z "$REPO_URL" ]; then
  echo "Please choose a template:"
  echo "1) SFU Full Stack Template"
  echo "2) AWS Lambda App Template"
  echo -n "Enter the number corresponding to your choice (1 or 2): "
  read -r template_choice

  case $template_choice in
    1)
      REPO_URL="https://github.com/sixfeetup/scaf-fullstack-template.git"
      ;;
    2)
      REPO_URL="https://github.com/sixfeetup/scaf-aws-lambda-app-template.git"
      ;;
    *)
      echo "Invalid choice. Using default SFU Full Stack Template."
      REPO_URL="https://github.com/sixfeetup/scaf-fullstack-template.git"
      ;;
  esac
fi

echo "COPIER_OPTIONS: ${COPIER_OPTIONS[*]}"
echo "REPO_URL: $REPO_URL"

echo "Creating your project..."

# Check if copier, black, and isort are all available directly, otherwise fall back to uv
if command -v copier &>/dev/null && command -v black &>/dev/null && command -v isort &>/dev/null; then
    copier copy "${COPIER_OPTIONS[@]}" "$REPO_URL" "$PROJECT_SLUG" --trust -d "is_project_slug=$COPIER_SLUG"
else
    uv run --with isort,black,copier copier copy "${COPIER_OPTIONS[@]}" "$REPO_URL" "$PROJECT_SLUG" --trust -d "is_project_slug=$COPIER_SLUG"
fi

# Check if copier command failed
copier_exit_code=$?
if [ $copier_exit_code -ne 0 ]; then
  echo "Failed to create project."
  exit 1
fi
"""
