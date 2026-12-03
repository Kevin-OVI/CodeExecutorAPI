#!/usr/bin/env bash
# Pull the sandbox images the acceptance suite runs, into the account that runs the API.
#
# The API runs `podman run --pull=never <PODMAN_IMAGE_PREFIX>-<environment>` (see
# code_executor_api/executor/podman_executor.py), so the images have to be in that account's own
# rootless storage under exactly those names before the suite starts.
#
# Run as the account that runs the API, with XDG_RUNTIME_DIR set.

set -euo pipefail

# The runner's XDG_* paths point into /home/runner, which this account cannot traverse, and podman
# resolves its rootless config and storage from them (see run-suite.sh). HOME and XDG_RUNTIME_DIR
# are passed in by the workflow and are the only ones wanted.
unset XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME
# Podman spawns helpers that inherit the working directory, and the step's is the runner's
# workspace, which this account cannot enter.
cd "${HOME:?HOME must be set}"

IMAGE_PREFIX=${IMAGE_PREFIX:?IMAGE_PREFIX must be set, e.g. ghcr.io/owner/code-executor}
# The full commit sha, so a run tests the images built from the same commit when they exist. Falls
# back to :latest, which is what a run of a commit images.yml never built for (a branch, or the
# commit that introduces this workflow) gets.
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
    if [ -n "$SHORT_SHA" ] && podman pull --quiet "${image}:sha-${SHORT_SHA}" >/dev/null 2>&1; then
        # `podman run <name>` resolves :latest, so the tag the image was pulled under has to be
        # applied as :latest as well.
        podman tag "${image}:sha-${SHORT_SHA}" "${image}:latest"
        echo "Pulled ${image}:sha-${SHORT_SHA}"
    else
        echo "warning: ${image}:sha-${SHORT_SHA:-none} is not available, pulling :latest" >&2
        echo "::warning::no image built for this commit (${image}:sha-${SHORT_SHA:-none}); the suite is running against :latest, which may predate the checkout"
        podman pull --quiet "${image}:latest" >/dev/null
        fallbacks+=("$environment")
    fi
done

podman images --format '{{.Repository}}:{{.Tag}}  {{.Size}}'

if [ ${#fallbacks[@]} -gt 0 ]; then
    echo "Fell back to :latest for: ${fallbacks[*]}"
fi
