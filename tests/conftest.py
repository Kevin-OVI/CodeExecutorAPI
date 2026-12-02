"""Fixtures, options and opt-in gates for the acceptance suite.

The suite drives a *running* server over HTTP; nothing here imports the API. `Config` mirrors
the server's limits rather than discovering them, so a limit set in the server's environment
must be passed here too, and every assertion derived from one names its flag on failure.

Opt-in groups need a server whose limits are small enough to reach - a 20s EXECUTION_TIMEOUT
is not something a test can wait out - so each names its requirement in `GROUPS` and stays
skipped (loudly, with that requirement) until its `--check-<group>` flag is passed.
"""

import asyncio
import dataclasses
import functools
from typing import AsyncIterator, Awaitable, Callable

import aiohttp
import pytest

from tests.client import owned_sessions


@dataclasses.dataclass(frozen=True, slots=True)
class Config:
    """The server's configured limits, mirrored so tests can size their probes.

    Every field mirrors one environment variable from code_executor_api/config.py; the CLI
    flag is the field name with underscores as dashes. Defaults match the server's own
    defaults, so a default-configured server needs no flags at all. Nothing validates these
    against the running server, so every assertion derived from one names the flag in its
    failure message.
    """
    max_session_size: int = dataclasses.field(default=104_857_600, metadata={
        "env": "MAX_SESSION_SIZE", "help": "bytes; sizes the quota probe write"})
    max_session_entries: int = dataclasses.field(default=32_768, metadata={
        "env": "MAX_SESSION_ENTRIES", "help": "inodes; sizes the quota inode probe"})
    max_result_attachments: int = dataclasses.field(default=256, metadata={
        "env": "MAX_RESULT_ATTACHMENTS", "help": "used by the partial-result check"})
    max_code_length: int = dataclasses.field(default=65_536, metadata={
        "env": "MAX_CODE_LENGTH", "help": "bytes; sizes the oversized-code probe"})
    max_output_size: int = dataclasses.field(default=10_485_760, metadata={
        "env": "MAX_OUTPUT_SIZE", "help": "bytes; sizes the output-truncation probe"})
    container_pids_limit: int = dataclasses.field(default=128, metadata={
        "env": "CONTAINER_PIDS_LIMIT", "help": "sizes the process-creation probe"})
    container_ulimit_nofile: int = dataclasses.field(default=1024, metadata={
        "env": "CONTAINER_ULIMIT_NOFILE", "help": "the RLIMIT_NOFILE the container must report"})
    max_file_size: int = dataclasses.field(default=268_435_456, metadata={
        "env": "CONTAINER_ULIMIT_FSIZE", "help": "bytes; sizes the per-file 413 probe"})
    execution_timeout: int = dataclasses.field(default=20, metadata={
        "env": "EXECUTION_TIMEOUT", "help": "seconds; sizes the overrun probe"})
    max_sessions: int = dataclasses.field(default=64, metadata={
        "env": "MAX_SESSIONS", "help": "sizes the capacity probe"})
    max_concurrent_executions: int = dataclasses.field(default=4, metadata={
        "env": "MAX_CONCURRENT_EXECUTIONS", "help": "sizes the concurrency probe"})
    lock_wait_timeout: int = dataclasses.field(default=30, metadata={
        "env": "SESSION_LOCK_WAIT_TIMEOUT_SECONDS", "help": "seconds; how long a 409 should take"})
    inactivity_timeout: int = dataclasses.field(default=7200, metadata={
        "env": "SESSION_INACTIVITY_TIMEOUT_SECONDS", "help": "seconds; how long expiry takes"})
    sweep_interval: int = dataclasses.field(default=60, metadata={
        "env": "SESSION_SWEEP_INTERVAL_SECONDS", "help": "seconds; added to the expiry wait"})
    eviction_min_idle: int = dataclasses.field(default=300, metadata={
        "env": "SESSION_EVICTION_MIN_IDLE_SECONDS", "help": "seconds; how long the capacity probe waits for a session to become evictable"})
    session_root: str = dataclasses.field(default="", metadata={
        "env": "SESSION_ROOT_DIRECTORY",
        "help": "the server's session directory on this host, for the host-side checks"})


@dataclasses.dataclass(frozen=True, slots=True)
class Group:
    name: str
    opt_in: bool = False
    requires: str = ""  # the server configuration this group needs, reported when gated


GROUPS: tuple[Group, ...] = (
    Group("core"),
    Group("languages"),
    Group("sandbox"),
    Group("results"),
    Group("errors"),
    Group("network"),
    Group("timeout", opt_in=True, requires="EXECUTION_TIMEOUT small (5s or less), passed as --execution-timeout"),
    Group("capacity", opt_in=True,
          requires="MAX_SESSIONS and MAX_CONCURRENT_EXECUTIONS both small (4 or less) and "
                   "SESSION_EVICTION_MIN_IDLE_SECONDS small (2s), passed as --max-sessions/"
                   "--max-concurrent-executions/--eviction-min-idle; run this group on its own, since it "
                   "saturates limits the other tests need"),
    Group("lock", opt_in=True,
          requires="SESSION_LOCK_WAIT_TIMEOUT_SECONDS small (2s or less), passed as --lock-wait-timeout"),
    Group("sweep", opt_in=True,
          requires="SESSION_INACTIVITY_TIMEOUT_SECONDS and SESSION_SWEEP_INTERVAL_SECONDS both small "
                   "(5s/2s), passed as --inactivity-timeout/--sweep-interval"),
    Group("fsize", opt_in=True,
          requires="CONTAINER_ULIMIT_FSIZE well below MAX_SESSION_SIZE (say 1 MiB), passed as "
                   "--max-file-size; C# needs the production 256 MiB, so skip the languages group there"),
    Group("host", opt_in=True,
          requires="running on the API host, with podman on PATH and --session-root set to the "
                   "server's SESSION_ROOT_DIRECTORY"),
    Group(
        "quota", opt_in=True,
        requires="SESSION_QUOTA_MOUNTPOINT set to a working XFS prjquota mount point; pass "
                 "--max-session-size/--max-session-entries if they differ from the defaults",
    ),
)

_GROUP_NAMES = frozenset(group.name for group in GROUPS)


def acceptance(
        *, group: str = "core", heavy: bool = False, timeout: float = 120.0,
) -> Callable[[Callable[..., Awaitable[None]]], Callable[..., Awaitable[None]]]:
    """Mark a test with its group and attach its time budget.

    The wrapper is the test's budget: `asyncio.timeout` cancels the body once it is spent, and
    the `session_id` fixture still deletes whatever the test was given. `group` doubles as the
    marker name, so `-m sandbox` selects a group; `heavy` marks the tests that stress the host
    or move a lot of data, for `--skip-heavy`.
    """
    if group not in _GROUP_NAMES:
        raise ValueError(f"unknown group {group!r}; the groups are {sorted(_GROUP_NAMES)}")

    def decorate(fn: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        @functools.wraps(fn)
        async def budgeted(*args: object, **kwargs: object) -> None:
            async with asyncio.timeout(timeout):
                await fn(*args, **kwargs)

        marked = getattr(pytest.mark, group)(budgeted)
        if heavy:
            marked = pytest.mark.heavy(marked)
        return marked

    return decorate


def _group_of(item: pytest.Item) -> str:
    """The group a test declares, from the marker `acceptance` attached."""
    for group in GROUPS:
        if item.get_closest_marker(group.name) is not None:
            return group.name
    raise ValueError(
        f"{item.nodeid} carries no group marker; every test needs @acceptance(...)"
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    suite = parser.getgroup("acceptance suite")
    suite.addoption(
        "--api-url", default="http://127.0.0.1:40003", help="Base URL for the API server",
    )
    suite.addoption(
        "--skip-heavy", action="store_true",
        help="Skip the tests that stress the host or move a lot of data",
    )
    suite.addoption(
        "--check-all", action="store_true",
        help="Enable every opt-in group at once. No single server configuration satisfies "
             "all of them, so this is for a purpose-built server",
    )
    for group in GROUPS:
        if group.opt_in:
            suite.addoption(
                f"--check-{group.name}", action="store_true",
                help=f"Also run the {group.name} tests (requires {group.requires})",
            )

    # One flag per Config field, so adding a limit is a one-line edit.
    for config_field in dataclasses.fields(Config):
        suite.addoption(
            f"--{config_field.name.replace('_', '-')}",
            type=int if config_field.type is int else str, default=config_field.default,
            help=f"The server's configured {config_field.metadata['env']} - "
                 f"{config_field.metadata['help']} (default: {config_field.default})",
        )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "heavy: stresses the host or moves a lot of data; --skip-heavy drops it",
    )
    for group in GROUPS:
        gate = f" Opt-in: pass --check-{group.name}." if group.opt_in else ""
        requires = f" Requires {group.requires}." if group.requires else ""
        config.addinivalue_line("markers", f"{group.name}: the {group.name} group.{requires}{gate}")

    if config.getoption("check_all"):
        print("--check-all: no single server configuration satisfies every opt-in group at "
              "once; expect failures unless this server was built for the combination.")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip what is not runnable against this server, with the reason it is not."""
    gated = {group.name: group for group in GROUPS if group.opt_in}
    enabled = {
        name for name in gated
        if config.getoption("check_all") or config.getoption(f"check_{name}")
    }
    skip_heavy = config.getoption("skip_heavy")

    for item in items:
        name = _group_of(item)
        if name in gated and name not in enabled:
            item.add_marker(pytest.mark.skip(
                reason=f"opt-in: pass --check-{name} (requires {gated[name].requires})"
            ))
        elif skip_heavy and item.get_closest_marker("heavy") is not None:
            item.add_marker(pytest.mark.skip(reason="heavy, and --skip-heavy was passed"))


@pytest.fixture
def api_url(request: pytest.FixtureRequest) -> str:
    return request.config.getoption("api_url")


@pytest.fixture(scope="session")
def cfg(pytestconfig: pytest.Config) -> Config:
    return Config(**{
        field.name: pytestconfig.getoption(field.name) for field in dataclasses.fields(Config)
    })


@pytest.fixture
async def client() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture
async def session_id(client: aiohttp.ClientSession, api_url: str) -> AsyncIterator[str]:
    async with owned_sessions(client, api_url, 1) as (only,):
        yield only
