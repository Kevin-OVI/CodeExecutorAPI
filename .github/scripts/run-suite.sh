#!/usr/bin/env bash
# Run the whole acceptance suite against four purpose-built API configurations.
#
# No single server configuration satisfies every group in tests/conftest.py: `capacity` works by
# saturating MAX_SESSIONS, which every other test needs headroom under, and `fsize` needs a
# per-file cap too small for `csharp` to build under. So each pass starts its own API process, on
# its own port and its own session root, runs the groups that configuration can satisfy, and stops
# it again. Every group runs in exactly one pass, which check_group_coverage() enforces against
# tests/conftest.py so a group added later cannot be silently left out.
#
# Run as the account that runs the API, with XDG_RUNTIME_DIR set and the images already pulled.

set -uo pipefail

REPO_DIR=${REPO_DIR:-/home/codeexec/CodeExecutorAPI}
PYTHON=${PYTHON:-${REPO_DIR}/.venv/bin/python}
SESSION_MOUNT=${SESSION_MOUNT:-/var/lib/code_executor}
LOG_DIR=${LOG_DIR:-/tmp}
IMAGE_PREFIX=${IMAGE_PREFIX:?IMAGE_PREFIX must be set, e.g. ghcr.io/owner/code-executor}
# Every executed container runs on this network. `pasta` is what setup_vm.sh uses: each container
# gets its own namespace with its own userspace uplink instead of a shared bridge, so no two
# containers can address each other. A Podman too old for pasta is handled by falling back to
# slirp4netns, which is the same shape of network.
CONTAINER_NETWORK=${CONTAINER_NETWORK:-pasta}
# Seconds to wait for a freshly started API to answer /health.
STARTUP_TIMEOUT=60

export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
export HOME=${HOME:-/home/$(id -un)}
# Podman resolves its rootless config and storage from HOME and the XDG_* paths, and the runner's
# point into /home/runner, which this account cannot traverse: the failure reads "stat
# /home/runner/.config/containers/storage.conf: permission denied". The two above are the only ones
# wanted; the rest are the runner's, not this account's.
unset XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME
# Podman also spawns helpers that inherit the working directory, and the step starts this script in
# the runner's workspace, which this account cannot enter ("cannot chdir to
# /home/runner/work/...: Permission denied"). The checkout copied for the service account is both
# readable and where pytest has to run anyway.
cd "$REPO_DIR" || { printf 'error: cannot enter %s\n' "$REPO_DIR" >&2; exit 1; }

PASSES=(main tuned fsize capacity)

# Which groups each pass runs, space-separated. Together these are every group in
# tests/conftest.py.
declare -A PASS_GROUPS=(
    [main]="core languages sandbox results errors network host quota"
    [tuned]="timeout lock sweep"
    [fsize]="fsize"
    [capacity]="capacity"
)

# The server environment each pass adds on top of COMMON_ENV, space-separated.
declare -A PASS_ENV=(
    [main]=""
    [tuned]="EXECUTION_TIMEOUT=8 SESSION_LOCK_WAIT_TIMEOUT_SECONDS=2 SESSION_INACTIVITY_TIMEOUT_SECONDS=5 SESSION_SWEEP_INTERVAL_SECONDS=2"
    [fsize]="CONTAINER_ULIMIT_FSIZE=1048576"
    [capacity]="MAX_SESSIONS=4 MAX_CONCURRENT_EXECUTIONS=2 SESSION_EVICTION_MIN_IDLE_SECONDS=2"
)

# One value flag per tuned limit, space-separated. The suite mirrors the server's limits rather
# than discovering them, so these have to agree with PASS_ENV or the assertion messages say they
# do not (tests/conftest.py, Config).
declare -A PASS_VALUES=(
    [main]=""
    [tuned]="--execution-timeout 8 --lock-wait-timeout 2 --inactivity-timeout 5 --sweep-interval 2"
    [fsize]="--max-file-size 1048576"
    [capacity]="--max-sessions 4 --max-concurrent-executions 2 --eviction-min-idle 2"
)

# The groups pytest skips unless its own --check-<group> flag is passed. Everything else runs
# unconditionally.
OPT_IN_GROUPS=(timeout capacity lock sweep fsize host quota)

ENVIRONMENTS=(base bash python node gcc java dotnet rust)

# Set while a pass's API process is running, so a failure part-way through still stops it.
SERVER_PID=

die() { printf '\nerror: %s\n' "$*" >&2; exit 1; }

is_opt_in() {
    local group
    for group in "${OPT_IN_GROUPS[@]}"; do
        [ "$group" = "$1" ] && return 0
    done
    return 1
}

join_or() {
    local joined='' group
    for group in "$@"; do
        joined=${joined:+${joined} or }${group}
    done
    printf '%s' "$joined"
}

free_port() {
    # Chosen per pass rather than fixed: a fixed number only works if it happens to be free on
    # the runner image, and a bind conflict there reads as "the server did not start".
    "$PYTHON" - <<'PY'
import socket

with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    print(probe.getsockname()[1])
PY
}

check_images() {
    local environment
    for environment in "${ENVIRONMENTS[@]}"; do
        podman image exists "${IMAGE_PREFIX}-${environment}:latest" || die \
            "${IMAGE_PREFIX}-${environment}:latest is missing - executor_images/pull.sh has to run first"
    done
    printf 'all %s images are present\n' "${#ENVIRONMENTS[@]}"
}

check_container_network() {
    local image="${IMAGE_PREFIX}-base"
    if podman run --rm --net="$CONTAINER_NETWORK" "$image" true >/dev/null 2>&1; then
        printf 'executed code runs on the %s network\n' "$CONTAINER_NETWORK"
        return 0
    fi
    if [ "$CONTAINER_NETWORK" != slirp4netns ] &&
        podman run --rm --net=slirp4netns "$image" true >/dev/null 2>&1; then
        echo "::warning::$CONTAINER_NETWORK is not usable here, falling back to slirp4netns"
        CONTAINER_NETWORK=slirp4netns
        return 0
    fi
    die "neither $CONTAINER_NETWORK nor slirp4netns could run $image"
}

check_group_coverage() {
    local declared name pass group found
    declared=$(cd "$REPO_DIR" && "$PYTHON" - <<'PY'
import tests.conftest

for group in tests.conftest.GROUPS:
    print(group.name)
PY
) || die "could not read the group list from tests/conftest.py"
    [ -n "$declared" ] || die "tests/conftest.py declares no groups"

    local -a declared_groups=() group_list=()
    mapfile -t declared_groups <<<"$declared"

    for name in "${declared_groups[@]}"; do
        found=0
        for pass in "${PASSES[@]}"; do
            read -r -a group_list <<<"${PASS_GROUPS[$pass]}"
            for group in "${group_list[@]}"; do
                [ "$group" = "$name" ] && found=$((found + 1))
            done
        done
        [ "$found" -eq 1 ] || die \
            "group '$name' is claimed by $found of the ${#PASSES[@]} passes, and every group has to run in exactly one"
    done

    for pass in "${PASSES[@]}"; do
        read -r -a group_list <<<"${PASS_GROUPS[$pass]}"
        for group in "${group_list[@]}"; do
            printf '%s\n' "${declared_groups[@]}" | grep -qx "$group" || die \
                "the $pass pass claims '$group', which tests/conftest.py does not declare"
        done
    done
    printf '%s groups, each claimed by exactly one pass\n' "${#declared_groups[@]}"
}

reset_session_root() {
    local root=$1
    if [ -d "$root" ] && [ -n "$(ls -A "$root" 2>/dev/null)" ]; then
        # Session directories belong to the container uid, which this account cannot traverse
        # directly; `podman unshare` is the same way into the user namespace the API's file helper
        # uses.
        podman unshare rm -rf "$root" >/dev/null 2>&1 || true
    fi
    mkdir -p "$root"
}

start_api() {
    local port=$1 root=$2 prefix=$3
    shift 3

    SERVER_PID=
    (
        cd "$REPO_DIR" || exit 1
        # `exec` so the pid below is the server, not a subshell around it.
        exec env "${COMMON_ENV[@]}" "$@" "SESSION_ROOT_DIRECTORY=$root" \
            "$PYTHON" -O app.py --port "$port"
    ) >"${prefix}-server.log" 2>&1 &
    SERVER_PID=$!

    local waited=0
    while ! curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; do
        if ! kill -0 "$SERVER_PID" 2>/dev/null; then
            printf 'the server exited before it answered /health on port %s:\n' "$port"
            cat "${prefix}-server.log"
            printf 'listening sockets, for the case where the port was taken:\n'
            ss -ltn 2>/dev/null | head -20 || true
            SERVER_PID=
            return 1
        fi
        if [ "$waited" -ge "$STARTUP_TIMEOUT" ]; then
            printf 'the server did not answer /health within %ss:\n' "$STARTUP_TIMEOUT"
            cat "${prefix}-server.log"
            stop_api
            return 1
        fi
        sleep 1
        waited=$((waited + 1))
    done
}

stop_api() {
    local pid=${SERVER_PID:-}
    [ -n "$pid" ] || return 0
    kill -TERM "$pid" 2>/dev/null || true
    local waited=0
    while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt 30 ]; do
        sleep 1
        waited=$((waited + 1))
    done
    kill -KILL "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    SERVER_PID=
}

run_pass() {
    local name=$1
    local port
    port=$(free_port) || { printf 'error: could not find a free port\n' >&2; return 1; }
    local root="${SESSION_MOUNT}/sessions/${name}"
    local prefix="${LOG_DIR}/pass-${name}"
    local status group
    local -a groups=() server_env=() values=() pytest_args=()
    read -r -a groups <<<"${PASS_GROUPS[$name]}"
    read -r -a server_env <<<"${PASS_ENV[$name]}"
    read -r -a values <<<"${PASS_VALUES[$name]}"

    reset_session_root "$root"

    pytest_args=(
        --api-url "http://127.0.0.1:${port}"
        --tb short
        -p no:cacheprovider
        -m "$(join_or "${groups[@]}")"
    )
    for group in "${groups[@]}"; do
        if is_opt_in "$group"; then
            pytest_args+=("--check-${group}")
        fi
    done
    # The host group reads the server's session directory off the filesystem, so the pass's own
    # root is what it has to be told; passing it to the other passes is harmless.
    pytest_args+=("${values[@]}" --session-root "$root")

    printf '\n== %s pass: API on port %s, sessions in %s\n' "$name" "$port" "$root"
    printf '   cwd: %s\n' "$PWD"
    printf '   server: %s\n' "${COMMON_ENV[*]} ${server_env[*]}"
    printf '   pytest: %s\n' "${pytest_args[*]}"

    if ! start_api "$port" "$root" "$prefix" "${server_env[@]}"; then
        stop_api
        reset_session_root "$root"
        printf '== %s pass FAILED: the server did not start\n' "$name"
        return 1
    fi

    # The tests directory is passed explicitly rather than left to pytest.ini's `testpaths`.
    # pytest preloads the conftest files of the paths it is handed *before* it parses the command
    # line, and every option this suite takes - --api-url, --check-<group>, the value flags - is
    # defined in tests/conftest.py. Left to testpaths, that loading depended on the ini being
    # discovered, which on the runner it was not: pytest then rejected the options it needed in
    # order to know about them ("unrecognized arguments: --api-url ..."), with rootdir inferred
    # from the --session-root value instead.
    (
        cd "$REPO_DIR" || exit 1
        exec "$PYTHON" -m pytest \
            -c "$REPO_DIR/pytest.ini" \
            --rootdir "$REPO_DIR" \
            "${pytest_args[@]}" \
            "$REPO_DIR/tests"
    ) 2>&1 | tee "${prefix}-pytest.log"
    status=${PIPESTATUS[0]}

    stop_api
    reset_session_root "$root"

    if [ "$status" -ne 0 ]; then
        printf '== %s pass FAILED (pytest exit %s); logs: %s-server.log %s-pytest.log\n' \
            "$name" "$status" "$prefix" "$prefix"
        return 1
    fi
    printf '== %s pass PASSED\n' "$name"
}

main() {
    local pass failures=0
    local -a summary=()

    check_images
    check_group_coverage
    check_container_network

    # What every pass shares. SESSION_QUOTA_COMMAND is one argv prefix the API shlex-splits, not
    # three separate assignments, so it stays a single value.
    COMMON_ENV=(
        "SESSION_QUOTA_MOUNTPOINT=${SESSION_MOUNT}"
        "SESSION_QUOTA_COMMAND=sudo -n /usr/sbin/xfs_quota"
        "CONTAINER_NETWORK=${CONTAINER_NETWORK}"
        "PODMAN_IMAGE_PREFIX=${IMAGE_PREFIX}"
    )

    for pass in "${PASSES[@]}"; do
        if run_pass "$pass"; then
            summary+=("$(printf '%-9s PASSED' "$pass")")
        else
            summary+=("$(printf '%-9s FAILED' "$pass")")
            failures=$((failures + 1))
        fi
    done

    printf '\n== Summary\n'
    printf '%s\n' "${summary[@]}"
    printf 'logs: %s/pass-*.log\n' "$LOG_DIR"
    [ "$failures" -eq 0 ] || die "$failures of ${#PASSES[@]} passes failed"
    printf 'every pass passed\n'
}

# Sourced, the definitions above are available on their own, which is how check_group_coverage()
# can be exercised without starting a server.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
