import asyncio
import pathlib
import shutil
import aiohttp
from tests.client import execute, new_session, podman_managed_containers
from tests.conftest import Config, acceptance


@acceptance(group="host", timeout=300.0)
async def test_no_leaked_containers(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """No container outlives the request that started it, including one that timed out.

    `podman run --rm` handles the ordinary exits; a run that is still going when its timeout
    fires has to be removed explicitly, and that removal happens in a cleanup path that
    nothing else observes.
    """
    assert shutil.which("podman"), "podman is not on PATH"

    before = podman_managed_containers()
    print(f"Managed containers before: {before or 'none'}")

    result = await execute(client, api_url, "bash", "echo quick", session_id=session_id)
    assert result["return_code"] == 0, f"The probe run failed: {result!r}"

    # Give an ordinary --rm teardown a moment to complete before looking.
    await asyncio.sleep(2)
    after = podman_managed_containers()
    leaked = [line for line in after if line not in before]
    print(f"Managed containers after: {after or 'none'}")
    assert not leaked, (
        f"Containers outlived their request: {leaked} -- these carry the "
        "code_executor_api.managed label, so they were started by this API and never removed"
    )
    print("No containers left behind (as expected)")

    # A busy loop that ignores SIGTERM - as the container's PID 1, any program without a
    # handler does - is what a graceful stop fails to end.
    result = await execute(client, api_url, "bash", "while :; do :; done", session_id=session_id)
    assert result["timed_out"] is True, (
        f"A never-ending loop was not marked timed out: {result!r} -- the server's "
        "EXECUTION_TIMEOUT may be far above --execution-timeout"
    )

    await asyncio.sleep(2)
    after = podman_managed_containers()
    leaked = [line for line in after if line not in before]
    print(f"Managed containers after a timed-out loop: {after or 'none'}")
    assert not leaked, (
        f"A timed-out busy loop outlived its request: {leaked} -- the program is PID 1 and "
        "ignores SIGTERM, so the cleanup has to SIGKILL it (`podman rm --force --time 0`) rather "
        "than wait out podman's stop grace period, which outlasts PODMAN_CHECK_TIMEOUT_SECONDS"
    )
    print("A timed-out busy loop left no container behind (as expected)")


@acceptance(group="host")
async def test_session_directory_removed(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    """Deleting a session removes its directory from disk, whatever executed code left there.

    Executed code owns the files it creates, including their permissions, so it can leave the
    session in a state the API has to cope with when cleaning up. The API reports 204 either
    way - only the filesystem shows whether the deletion actually happened.
    """
    assert cfg.session_root, "--session-root is required for this test"
    root = pathlib.Path(cfg.session_root)
    assert root.is_dir(), f"--session-root {cfg.session_root!r} is not a directory"

    before = {path.name for path in root.glob("code_executor_session_*")}
    session_id = await new_session(client, api_url)

    # A directory nothing can traverse without overriding its permissions. This is not a
    # privilege trick - it is what any ordinary program can do to its own files.
    result = await execute(
        client, api_url, "bash",
        "mkdir -p stubborn && echo content > stubborn/file.txt && chmod 000 stubborn && echo prepared",
        session_id=session_id,
    )
    assert result["return_code"] == 0, f"Preparing the unreadable directory failed: {result['output']!r}"

    created = {path.name for path in root.glob("code_executor_session_*")} - before
    assert len(created) == 1, (
        f"Expected exactly one new session directory under {cfg.session_root!r}, found {created} "
        "-- is --session-root pointing at the server's SESSION_ROOT_DIRECTORY?"
    )
    directory = root / created.pop()
    print(f"Session directory on disk: {directory}")

    async with client.delete(f"{api_url}/sessions/{session_id}") as response:
        assert response.status == 204, f"DELETE session failed: {response.status}"

    await asyncio.sleep(1)
    assert not directory.exists(), (
        f"DELETE reported success but {directory} is still on disk. Executed code left a "
        "directory the API cannot traverse, and the recursive removal ignores errors, so the "
        "session's files - and the session directory itself - survive its deletion. Nothing "
        "ever removes them: the inactivity sweep takes the same path and fails the same way."
    )
    print("The session directory is gone from disk after DELETE (as expected)")


@acceptance(group="host")
async def test_no_orphan_session_directories(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    """Throwaway sessions leave nothing behind on disk."""
    assert cfg.session_root, "--session-root is required for this test"
    root = pathlib.Path(cfg.session_root)
    assert root.is_dir(), f"--session-root {cfg.session_root!r} is not a directory"

    before = {path.name for path in root.glob("code_executor_session_*")}
    for attempt in range(3):
        result = await execute(client, api_url, "bash", f"echo ephemeral-{attempt} > leftover.txt")
        assert result["return_code"] == 0, f"Ephemeral execute failed: {result!r}"

    await asyncio.sleep(1)
    after = {path.name for path in root.glob("code_executor_session_*")}
    orphans = after - before
    print(f"Session directories before: {len(before)}, after: {len(after)}")
    assert not orphans, (
        f"Throwaway /execute sessions left directories behind: {sorted(orphans)}"
    )
    print("Throwaway sessions left no directories on disk (as expected)")
