#!/usr/bin/env bash
# Provision a GitHub-hosted Ubuntu runner to run the acceptance suite.
#
# The suite drives a real deployment over HTTP (see tests/conftest.py), so the runner needs what
# CodeExecutorAPI-VM/setup_vm.sh builds into its guest: rootless Podman under a dedicated account,
# an XFS filesystem with project quotas for the session directories, and that account's
# development dependencies. Left out is everything that exists there only because a VM is
# long-lived: the systemd unit and its restart policy, the nftables rule (the API stays on
# loopback here, which is what test_api_unreachable_from_sandbox asserts), the reboot, and the
# `git clone` - the checkout is copied in instead.
#
# Runs as root. Idempotent enough to re-run by hand on a development machine.

set -euo pipefail

# Must match the account the workflow runs the API and pytest as, and the uid it passes as
# XDG_RUNTIME_DIR.
SERVICE_USER=codeexec
SERVICE_UID=4100
SERVICE_HOME=/home/${SERVICE_USER}
REPO_DIR=${SERVICE_HOME}/CodeExecutorAPI
SESSION_MOUNT=/var/lib/code_executor
SESSION_IMAGE=${SESSION_MOUNT}.img
SESSION_IMAGE_SIZE=4G
# The eight sandbox images, the session filesystem and the venv together need about 15 GB; the
# floor leaves room for the pulls' scratch space.
MIN_FREE_GB=20
# The uid executed code runs as inside the container, from code_executor_api/config.py.
CONTAINER_USER_ID=4000

SOURCE_DIR=${GITHUB_WORKSPACE:-$(pwd)}

log() { printf '\n== %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "this script must run as root"

log "Checking free disk space"
# Nothing is deleted: the ubuntu-24.04 image has a 145 GB disk with about 86 GB free, and this job
# needs about 15 GB (8 GiB of images, the 4 GiB session filesystem, the venv). Deleting the
# preinstalled toolchains took three and a half minutes of every run for space that was never going
# to run out.
df -h /
available_gb=$(df --output=avail -BG / | tail -n 1 | tr -dc '0-9')
[ -n "$available_gb" ] || die "could not read the free space on /"
[ "$available_gb" -ge "$MIN_FREE_GB" ] || \
    die "only ${available_gb}G free on /, the images and the session filesystem need about 15G"

log "Installing Podman and the rootless plumbing"
# Most of the rootless packages are only Recommends of podman, so they are named explicitly:
# uidmap provides newuidmap/newgidmap (without them no user namespace exists at all), passt is
# the per-container network the suite expects, netavark/aardvark-dns are the network backend,
# fuse-overlayfs is the fallback storage driver, and dbus-user-session makes `systemctl --user`
# work for the service account.
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
    podman uidmap passt slirp4netns netavark aardvark-dns fuse-overlayfs \
    dbus-user-session xfsprogs sudo python3-venv curl ca-certificates rsync

log "Allowing unprivileged user namespaces"
# Ubuntu 23.10 and later restrict unprivileged user namespaces through AppArmor, which is
# exactly what rootless Podman needs. Debian 13 - what setup_vm.sh targets - has no such
# restriction, and neither does a kernel without the knob, hence the guard.
if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then
    printf 'kernel.apparmor_restrict_unprivileged_userns = 0\n' > /etc/sysctl.d/99-rootless-podman.conf
    sysctl -q -p /etc/sysctl.d/99-rootless-podman.conf
fi

log "Creating the service account"
# The API runs as this account, never as root: it parses untrusted multipart input and handles
# filenames chosen by executed code. The uid is pinned only so the workflow's XDG_RUNTIME_DIR is
# a predictable path; it is unrelated to CONTAINER_USER_ID, which is the container-side id.
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --create-home --uid "$SERVICE_UID" --shell /bin/bash "$SERVICE_USER"
fi

# Rootless Podman maps container ids from 1 up into the subordinate range in order, so the range
# has to be wider than CONTAINER_USER_ID - the conventional 65536-wide allocation is ample, a
# hand-trimmed one is not (README, "Requirements").
grep -q "^${SERVICE_USER}:" /etc/subuid || usermod --add-subuids 100000-165535 "$SERVICE_USER"
grep -q "^${SERVICE_USER}:" /etc/subgid || usermod --add-subgids 100000-165535 "$SERVICE_USER"
for file in /etc/subuid /etc/subgid; do
    entry=$(grep -m1 "^${SERVICE_USER}:" "$file") || die "no $SERVICE_USER entry in $file"
    # The line is `name:start:count`, so it only splits into three fields with IFS=:.
    IFS=: read -r _ range_start range_count <<<"$entry"
    [ -n "$range_start" ] && [ -n "$range_count" ] || die \
        "could not parse the $file entry for $SERVICE_USER: '$entry'"
    [ $((range_start + range_count)) -gt "$CONTAINER_USER_ID" ] || die \
        "the $file range ${range_start}-$((range_start + range_count - 1)) does not reach CONTAINER_USER_ID ($CONTAINER_USER_ID)"
done

log "Delegating xfs_quota"
# Per-session XFS project quotas are the only thing left that needs privilege: xfs_quota -x
# issues quotactl(2), i.e. CAP_SYS_ADMIN. Delegate exactly that one binary instead of running
# the API as root. sudoers matches arguments as a single concatenated string, so the trailing
# '*' covers every invocation the API makes, including the two-command setup call.
cat > /etc/sudoers.d/code-executor-quota <<EOF
${SERVICE_USER} ALL=(root) NOPASSWD: /usr/sbin/xfs_quota -x -c *
EOF
chmod 0440 /etc/sudoers.d/code-executor-quota
visudo -cf /etc/sudoers.d/code-executor-quota >/dev/null

log "Delegating cgroup controllers to the service account's manager"
# Without cpu/memory delegated to the user slice, rootless Podman silently drops --memory,
# --memory-swap and --cpus with only a warning: the sandbox would keep its other hardening but
# lose its resource caps, and test_memory_limit is what notices.
install -d /etc/systemd/system/user@.service.d
cat > /etc/systemd/system/user@.service.d/delegate.conf <<'EOF'
[Service]
Delegate=cpu cpuset io memory pids
EOF
systemctl daemon-reload
# Lingering gives the account a systemd manager with no login session, which is what makes the
# delegation and /run/user/${SERVICE_UID} exist.
loginctl enable-linger "$SERVICE_USER"
systemctl start "user@${SERVICE_UID}.service"

log "Creating the XFS session filesystem"
# A loopback image with project quotas: MAX_SESSION_SIZE and MAX_SESSION_ENTRIES are enforced by
# nothing else, and app.py refuses to start without a quota mount point unless it is told to.
# This is the same fixture the README documents for development.
install -d -m 0755 "$SESSION_MOUNT"
if ! mountpoint -q "$SESSION_MOUNT"; then
    [ -f "$SESSION_IMAGE" ] || fallocate -l "$SESSION_IMAGE_SIZE" "$SESSION_IMAGE"
    # -f so a re-run replaces a filesystem an interrupted run left behind; nothing in it survives
    # between runs that is worth keeping.
    mkfs.xfs -q -f "$SESSION_IMAGE"
    mount -o loop,prjquota "$SESSION_IMAGE" "$SESSION_MOUNT"
fi
# Owned by the service account and closed to everyone else: session directories inside belong to
# the container uid, and this mode is what keeps code escaping one container from traversing into
# another session. Podman and the API's file helper work as the user namespace's root, which is
# this account, so neither is affected.
chown "${SERVICE_USER}:${SERVICE_USER}" "$SESSION_MOUNT"
chmod 0700 "$SESSION_MOUNT"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0700 "${SESSION_MOUNT}/sessions"
# Without this, every session creation fails with a 500.
quota_state=$(xfs_quota -x -c 'state' "$SESSION_MOUNT") || \
    die "xfs_quota -x -c state failed for $SESSION_MOUNT"
printf '%s\n' "$quota_state"
printf '%s\n' "$quota_state" | awk '
    /^Project quota state/ { project = 1 }
    project && /Enforcement: ON/ { enforced = 1 }
    END { exit !enforced }
' || die "project quota enforcement is off for $SESSION_MOUNT"

log "Copying the checkout to the service account"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" "$SERVICE_HOME"
rm -rf "$REPO_DIR"
rsync -a --exclude .git --exclude .venv --exclude .pytest_cache "${SOURCE_DIR}/" "${REPO_DIR}/"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "$REPO_DIR"

log "Installing the development dependencies"
runuser -u "$SERVICE_USER" -- env HOME="$SERVICE_HOME" python3 -m venv "${REPO_DIR}/.venv"
runuser -u "$SERVICE_USER" -- env HOME="$SERVICE_HOME" "${REPO_DIR}/.venv/bin/python3" \
    -m pip install --quiet --upgrade pip
runuser -u "$SERVICE_USER" -- env HOME="$SERVICE_HOME" "${REPO_DIR}/.venv/bin/python3" \
    -m pip install --quiet -r "${REPO_DIR}/requirements-dev.txt"

log "Checking the Podman setup"
runtime_dir=/run/user/${SERVICE_UID}
# The account's own commands run from a clean environment, and from its own home. The step inherits
# the runner's HOME and XDG_* paths, all of them pointing into /home/runner, which this account
# cannot traverse - podman resolves its rootless config and storage from them and fails with
# "stat /home/runner/.config/containers/storage.conf: permission denied" - and it inherits the
# runner's working directory too, which the helpers it spawns cannot chdir into
# ("cannot chdir to /home/runner/work/...: Permission denied").
as_service() {
    (
        cd "$SERVICE_HOME" || exit 1
        runuser -u "$SERVICE_USER" -- env -i \
            HOME="$SERVICE_HOME" \
            USER="$SERVICE_USER" \
            LOGNAME="$SERVICE_USER" \
            PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
            XDG_RUNTIME_DIR="$runtime_dir" \
            "$@"
    )
}
if ! rootless=$(as_service podman info --format '{{.Host.Security.Rootless}}'); then
    # Dumped before dying: under `set -e` a failing substitution would otherwise end the script
    # with nothing but an exit code. The expansions belong to the shell run as the service account.
    # shellcheck disable=SC2016
    as_service sh -c 'id; echo "HOME=$HOME XDG_CONFIG_HOME=${XDG_CONFIG_HOME:-unset} XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR"; ls -ld "$HOME" "$HOME/.config" 2>&1; podman info' >&2 || true
    die "podman info failed for $SERVICE_USER"
fi
[ "$rootless" = "true" ] || die \
    "podman is not running rootless for $SERVICE_USER ($rootless); without a user namespace executed code would run as a real host uid"
printf 'podman reports rootless=%s for %s\n' "$rootless" "$SERVICE_USER"

# Every session creation applies a project quota through exactly this delegation, with directory
# paths among the arguments (code_executor_api/sessions.py builds the same shape). A sudoers rule
# that does not match would turn all of them into 500s, so it is exercised here instead.
if ! as_service sudo -n /usr/sbin/xfs_quota -x -c 'state' "$SESSION_MOUNT" >/dev/null; then
    die "sudo -n /usr/sbin/xfs_quota failed for $SERVICE_USER, so every session creation would return 500 (see /etc/sudoers.d/code-executor-quota)"
fi
printf 'xfs_quota is delegated through sudo for %s (checked)\n' "$SERVICE_USER"

controllers_file="/sys/fs/cgroup/user.slice/user-${SERVICE_UID}.slice/cgroup.controllers"
[ -r "$controllers_file" ] || die "$controllers_file is missing, so user@${SERVICE_UID}.service is not running"
controllers=$(cat "$controllers_file")
for controller in cpu memory pids; do
    case " $controllers " in
        *" $controller "*) ;;
        *) die "cgroup controller $controller is not delegated to user@${SERVICE_UID}.service (controllers: $controllers)" ;;
    esac
done
printf 'delegated cgroup controllers: %s\n' "$controllers"

log "Provisioned"
printf 'service account: %s (uid %s), repository: %s\n' "$SERVICE_USER" "$SERVICE_UID" "$REPO_DIR"
printf 'session filesystem: %s (prjquota, enforcement on)\n' "$SESSION_MOUNT"
