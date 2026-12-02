import asyncio
import contextlib
import time
import aiohttp
from tests.client import execute
from tests.conftest import Config, acceptance


@acceptance(group="lock", timeout=300.0)
async def test_session_lock_timeout(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A request for a session that is busy gives up with 409 rather than queueing forever.

    One session runs one thing at a time. A caller that arrives mid-execution has to be told
    so, and told within a bounded time, instead of holding a connection open indefinitely.
    """
    holder = asyncio.create_task(execute(
        client, api_url, "bash", f"sleep {cfg.lock_wait_timeout * 3 + 5}; echo held",
        session_id=session_id, expected_status=200,
    ))
    try:
        await asyncio.sleep(1.5)  # let the holder take the lock before contending
        started = time.monotonic()
        async with client.get(f"{api_url}/sessions/{session_id}/files/") as response:
            status, body = response.status, (await response.text())[:160]
        waited = time.monotonic() - started
        print(f"GET on a busy session -> {status} after {waited:.1f}s {body!r}")

        assert status == 409, (
            f"Expected 409 for a request against a session busy for longer than "
            f"--lock-wait-timeout ({cfg.lock_wait_timeout}s), got {status}: {body!r} -- the "
            "server's SESSION_LOCK_WAIT_TIMEOUT_SECONDS may differ from --lock-wait-timeout"
        )
        assert waited >= cfg.lock_wait_timeout * 0.5, (
            f"The 409 came back in {waited:.1f}s, far sooner than the {cfg.lock_wait_timeout}s "
            "lock wait -- the request does not appear to have waited for the lock at all"
        )
        print("A busy session refuses a second caller with 409, after waiting (as expected)")
    finally:
        # Cancelling the client request would not stop the run - the server keeps going until
        # its own timeout - so wait for it, or the session is still locked at cleanup time.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(holder, timeout=cfg.execution_timeout + 30)
