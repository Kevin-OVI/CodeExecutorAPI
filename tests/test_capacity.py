import asyncio
import time
import aiohttp
from tests.client import execute, owned_sessions, plain
from tests.conftest import Config, acceptance


@acceptance(group="capacity", timeout=300.0)
async def test_session_capacity(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    """At MAX_SESSIONS, creating another evicts the least-recently-used idle session.

    Only a session idle for at least SESSION_EVICTION_MIN_IDLE_SECONDS, and not busy, can be
    evicted. While none qualifies, creation is refused with 503 and the API stays healthy: a
    caller that gets 503 can retry or free a session, which it can only do if the refusal left
    everything else working.
    """
    async with owned_sessions(client, api_url, cfg.max_sessions) as session_ids:
        print(f"Filled session capacity with {len(session_ids)} sessions")

        async def assert_refused(reason: str) -> None:
            async with client.post(f"{api_url}/sessions") as response:
                status, body = response.status, (await response.text())[:160]
            assert status == 503, (
                f"Expected 503 creating a session past --max-sessions ({cfg.max_sessions}) while "
                f"{reason}, got {status}: {body!r} -- the server's MAX_SESSIONS or "
                "SESSION_EVICTION_MIN_IDLE_SECONDS may differ from --max-sessions/--eviction-min-idle"
            )
            print(f"POST /sessions at capacity while {reason} -> 503 {body!r} (as expected)")

            # An ephemeral /execute needs a session of its own, so it is refused the same way
            # rather than running without one.
            data = aiohttp.FormData(default_to_multipart=True)
            data.add_field("language", "bash")
            data.add_field("code", "echo hi")
            async with client.post(f"{api_url}/execute", data=data) as response:
                status, body = response.status, (await response.text())[:160]
            assert status == 503, (
                f"Expected 503 for an ephemeral /execute at capacity while {reason}, got {status}: {body!r}"
            )
            print(f"POST /execute at capacity while {reason} -> 503 {body!r} (as expected)")

        async def touch(session_id: str) -> int:
            async with client.get(f"{api_url}/sessions/{session_id}/files/") as response:
                return response.status

        # 1. Every session was just created, so none is past the grace period yet.
        await assert_refused("every session is within the eviction grace period")

        # 2. Let them all age past the grace period, then use all but the oldest again: that
        # one is the only candidate, and creating a session must evict exactly it.
        await asyncio.sleep(cfg.eviction_min_idle + 1)
        for session_id in session_ids[1:]:
            assert await touch(session_id) == 200, f"Session {session_id} vanished before eviction"
        async with client.post(f"{api_url}/sessions") as response:
            status, body = response.status, (await response.text())[:160]
            assert status == 200, (
                f"Expected a session past --max-sessions ({cfg.max_sessions}) to evict an idle one, "
                f"got {status}: {body!r} -- the server's SESSION_EVICTION_MIN_IDLE_SECONDS may "
                f"differ from --eviction-min-idle ({cfg.eviction_min_idle}s)"
            )
            session_ids.append((await response.json())["session_id"])
        print("POST /sessions at capacity with an idle session -> 200 (as expected)")

        status = await touch(session_ids[0])
        assert status == 404, (
            f"Expected the least-recently-used session to have been evicted (404), got {status}"
        )
        for session_id in session_ids[1:]:
            assert await touch(session_id) == 200, (
                f"Session {session_id} was evicted, but it was more recently used than the oldest one"
            )
        print("Exactly the least-recently-used session was evicted (as expected)")

        # 3. A busy session is never evicted, however long it has been idle beforehand. Every
        # remaining session runs something at once; those queued for an execution slot hold
        # their session's lock too.
        live_ids = session_ids[1:]
        await asyncio.sleep(cfg.eviction_min_idle + 1)
        holders = [
            asyncio.create_task(execute(client, api_url, "bash", "sleep 4; echo held", session_id=session_id))
            for session_id in live_ids
        ]
        try:
            await asyncio.sleep(1.5)  # let every holder take its session's lock
            await assert_refused("every session is busy")
        finally:
            # Cancelling the client request would not stop the run, so wait for it, or the
            # sessions are still locked at cleanup time.
            results = await asyncio.gather(*holders, return_exceptions=True)
        for session_id, result in zip(live_ids, results):
            assert isinstance(result, dict) and result["return_code"] == 0, (
                f"A busy session broke while the server was at capacity: {session_id}: {result!r}"
            )
        print("Busy sessions still executed normally while at capacity (as expected)")

    async with client.post(f"{api_url}/sessions") as response:
        assert response.status == 200, (
            f"Capacity was not released after deleting the sessions: {response.status}"
        )
        recovered = (await response.json())["session_id"]
    async with client.delete(f"{api_url}/sessions/{recovered}") as response:
        assert response.status == 204
    print("Capacity is available again once sessions are deleted (as expected)")


@acceptance(group="capacity", timeout=300.0)
async def test_ephemeral_sessions_release_slots(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    """A throwaway /execute frees its slot, so they cannot accumulate.

    Running more of them back to back than the server could ever hold at once is the whole
    test: if any single call failed to clean up, this runs out of capacity partway through.
    """
    attempts = cfg.max_sessions + 3
    for attempt in range(1, attempts + 1):
        result = await execute(client, api_url, "bash", f"echo run-{attempt}")
        assert result["return_code"] == 0 and f"run-{attempt}" in plain(result["output"]), (
            f"Ephemeral execute {attempt} of {attempts} failed: {result!r} -- if this is a 503, "
            "throwaway sessions are not releasing their MAX_SESSIONS slots"
        )
    print(f"{attempts} back-to-back ephemeral executes all succeeded against a "
          f"--max-sessions of {cfg.max_sessions} (as expected)")


@acceptance(group="capacity", timeout=300.0)
async def test_concurrent_execution_limit(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    """More concurrent runs than MAX_CONCURRENT_EXECUTIONS queue; they do not all run at once.

    The limit exists to bound how much of the host executing code can occupy at any moment, so
    the observable property is timing: with a limit of N and 2N runs of the same duration, the
    whole batch cannot finish in the time one batch of N takes.
    """
    limit = cfg.max_concurrent_executions
    batch = limit * 2
    sleep_seconds = 3

    async with owned_sessions(client, api_url, batch) as session_ids:
        started = time.monotonic()
        results = await asyncio.gather(*(
            execute(client, api_url, "bash", f"sleep {sleep_seconds}; echo done", session_id=sid)
            for sid in session_ids
        ))
        elapsed = time.monotonic() - started

    print(f"{batch} concurrent executes against a limit of {limit} took {elapsed:.1f}s "
          f"(one sleep is {sleep_seconds}s)")
    for index, result in enumerate(results):
        assert result["return_code"] == 0, f"Concurrent execute {index} failed: {result!r}"

    assert elapsed >= sleep_seconds * 2 * 0.8, (
        f"{batch} runs against a --max-concurrent-executions of {limit} finished in {elapsed:.1f}s, "
        f"which is too fast for them to have been queued in batches of {limit} -- the semaphore "
        "does not appear to be limiting anything"
    )
    print(f"The batch was serialised into waves rather than run all at once (as expected)")
