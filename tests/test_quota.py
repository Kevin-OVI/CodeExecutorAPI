import aiohttp
from tests.client import execute, new_session, owned_sessions
from tests.conftest import Config, acceptance


@acceptance(group="quota", heavy=True, timeout=300.0)
async def test_disk_quota_enforcement(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Check that MAX_SESSION_SIZE stops both writers: executed code and the API itself.

    The probe deliberately fills its session to the byte quota and leaves it there, which is
    why every test gets its own session.
    """
    result = await execute(client, api_url, "bash", "dd if=/dev/zero of=small.bin bs=1M count=1 2>&1", session_id=session_id)
    print(f"Disk quota probe (1MiB write): output={result['output']!r} return_code={result['return_code']}")
    assert result["return_code"] == 0, f"A small write well under the quota unexpectedly failed: {result['output']!r}"

    probe_mib = cfg.max_session_size // (1024 * 1024) + 16
    result = await execute(client, api_url, "bash", f"dd if=/dev/zero of=quota_probe.bin bs=1M count={probe_mib} 2>&1", session_id=session_id)
    print(f"Disk quota probe ({probe_mib}MiB write): output={result['output']!r} return_code={result['return_code']}")
    assert result["return_code"] != 0, (
        "Writing well past --max-session-size from inside the container succeeded -- "
        "the session directory does not appear to be under an XFS project quota "
        "(check SESSION_QUOTA_MOUNTPOINT and that xfs_quota is usable by the API process)"
    )
    assert "no space" in result["output"].lower(), f"Unexpected failure mode, expected an ENOSPC error: {result['output']!r}"

    # The session now sits at its byte quota, so a host-mediated write has to be refused
    # too. The API keeps no byte accounting of its own - this 413 is the quota rejecting
    # the write, so it is the only test covering that path.
    upload_url = f"{api_url}/sessions/{session_id}/files/host_probe.bin"
    async with client.put(upload_url, data=b"x" * 65536) as response:
        body = await response.text()
    assert response.status == 413, (
        f"Expected 413 for a PUT into a session already at its byte quota, got {response.status}: {body}"
    )
    print(f"PUT into a session at its quota -> 413 {body}")

    async with client.get(upload_url) as response:
        assert response.status == 404, f"A rejected PUT left a file behind: {response.status}"
    print("GET the rejected upload -> 404 (as expected, nothing was left behind)")


@acceptance(group="quota", heavy=True, timeout=300.0)
async def test_inode_quota_enforcement(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    probe = cfg.max_session_entries + 256
    result = await execute(
        client, api_url, "bash",
        f"mkdir -p flood && cd flood && for i in $(seq 1 {probe}); do : > \"f_$i\" || exit 1; done",
        session_id=session_id,
    )
    print(f"Inode quota probe ({probe} empty files): return_code={result['return_code']} output={result['output']!r}")
    assert result["return_code"] != 0, (
        f"Creating {probe} files past --max-session-entries succeeded -- the session directory "
        "does not appear to be under an XFS project inode quota (check SESSION_QUOTA_MOUNTPOINT, "
        "that the filesystem is mounted prjquota rather than pqnoenforce, and that ihard was applied)"
    )
    assert "no space" in result["output"].lower(), (
        f"Expected an ENOSPC error (XFS reports project quotas as ENOSPC, not EDQUOT): {result['output']!r}"
    )


@acceptance(group="quota", heavy=True, timeout=300.0)
async def test_quota_survives_project_id_reuse(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    """A session that reuses a freed XFS project id is still enforced.

    Project ids are recycled, and the id carries the quota - so a session created right after
    another was deleted gets the id that was just filled to its limit. If the deletion's usage
    did not come back with it, the new session starts life already short of space.
    """
    filler = await new_session(client, api_url)
    probe_mib = cfg.max_session_size // (1024 * 1024) + 16
    try:
        result = await execute(
            client, api_url, "bash",
            f"dd if=/dev/zero of=filler.bin bs=1M count={probe_mib} 2>&1", session_id=filler,
        )
        assert result["return_code"] != 0 and "no space" in result["output"].lower(), (
            f"The filler session was not stopped by its quota: {result['output']!r}"
        )
        print(f"Filled a session to its byte quota (wrote until ENOSPC)")
    finally:
        async with client.delete(f"{api_url}/sessions/{filler}") as response:
            assert response.status == 204, f"DELETE of the filled session failed: {response.status}"

    # The next session is the one that gets the recycled id.
    async with owned_sessions(client, api_url, 1) as (successor,):
        result = await execute(
            client, api_url, "bash", "dd if=/dev/zero of=small.bin bs=1M count=8 2>&1",
            session_id=successor,
        )
        print(f"8MiB write into the successor session: return_code={result['return_code']} "
              f"output={result['output']!r}")
        assert result["return_code"] == 0, (
            f"A small write into a session that reused a just-freed project id failed: "
            f"{result['output']!r} -- the deleted session's usage was not released with its id, so "
            "the new session inherited a quota that is already spent"
        )
        print("A session reusing a freed project id has its full quota (as expected)")
