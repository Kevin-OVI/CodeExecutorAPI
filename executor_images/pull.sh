#!/usr/bin/env bash
# Pull the sandbox images the API runs, into the account that runs the API.
#
# This is the primary way to get the images onto a host: .github/workflows/images.yml builds them
# on GitHub and publishes them to ghcr.io, and this script pulls them from there. Build them
# locally with build.sh instead only when there is nothing to pull - a fork whose images.yml
# publishes under a different account, an offline host, or a change to the Containerfiles that
# has not been pushed yet.
#
# The API runs `podman run --pull=never <PODMAN_IMAGE_PREFIX>-<environment>` (see
# code_executor_api/executor/podman_executor.py), so the images have to be in that account's own
# rootless storage under exactly those names before the API starts.
#
# Run as the account that runs the API, with XDG_RUNTIME_DIR set:
#
#   executor_images/pull.sh                 # ghcr.io/kevin-ovi/code-executor-*, :latest
#   IMAGE_PREFIX=ghcr.io/some-fork/code-executor executor_images/pull.sh
#
# The packages are public, so no credentials are needed; set GITHUB_TOKEN (and optionally GH_ACTOR)
# to authenticate anyway, which a private package would need. In CI, .github/workflows/tests.yml
# additionally passes SHORT_SHA=<7-char commit sha> to pull the images built from the same commit,
# falling back to :latest with a warning when this commit has none.

set -euo pipefail

# The runner's XDG_* paths point into /home/runner, which this account cannot traverse, and podman
# resolves its rootless config and storage from them (see .github/scripts/run-suite.sh). HOME and
# XDG_RUNTIME_DIR are passed in by the caller and are the only ones wanted.
unset XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME
# Podman spawns helpers that inherit the working directory, and a CI step's is the runner's
# workspace, which this account cannot enter.
cd "${HOME:?HOME must be set}"

# What images.yml publishes for this repository: ghcr.io/<github.repository_owner, lowercased>/code-executor.
# A fork publishes under its own account, so it overrides this (and PODMAN_IMAGE_PREFIX) with its owner.
IMAGE_PREFIX=${IMAGE_PREFIX:-ghcr.io/kevin-ovi/code-executor}
# The full commit sha, so a CI run tests the images built from the same commit when they exist.
# Falls back to :latest, which is what a run of a commit images.yml never built for (a branch, or
# the commit that introduces this workflow) gets. Unset outside CI, where :latest is what is wanted.
SHORT_SHA=${SHORT_SHA:-}
ENVIRONMENTS=(base bash python node gcc java dotnet rust)

fallbacks=()

if [ -n "${GITHUB_TOKEN:-}" ]; then
    printf '%s' "$GITHUB_TOKEN" | podman login ghcr.io \
        --username "${GH_ACTOR:-github-actions}" --password-stdin >/dev/null
    echo "Logged in to ghcr.io as ${GH_ACTOR:-github-actions}."
else
    echo "No GITHUB_TOKEN: pulling anonymously, which needs the packages to be public."
fi

for environment in "${ENVIRONMENTS[@]}"; do
    image="${IMAGE_PREFIX}-${environment}"
    if [ -n "$SHORT_SHA" ]; then
        if podman pull --quiet "${image}:sha-${SHORT_SHA}" >/dev/null 2>&1; then
            # `podman run <name>` resolves :latest, so the tag the image was pulled under has to
            # be applied as :latest as well.
            podman tag "${image}:sha-${SHORT_SHA}" "${image}:latest"
            echo "Pulled ${image}:sha-${SHORT_SHA}"
            continue
        fi
        echo "warning: ${image}:sha-${SHORT_SHA} is not available, pulling :latest" >&2
        if [ -n "${GITHUB_ACTIONS:-}" ]; then
            echo "::warning::no image built for this commit (${image}:sha-${SHORT_SHA}); the suite is running against :latest, which may predate the checkout"
        fi
        fallbacks+=("$environment")
    fi
    podman pull --quiet "${image}:latest" >/dev/null
    echo "Pulled ${image}:latest"
done

podman images --format '{{.Repository}}:{{.Tag}}  {{.Size}}'

if [ ${#fallbacks[@]} -gt 0 ]; then
    echo "Fell back to :latest for: ${fallbacks[*]}"
fi
