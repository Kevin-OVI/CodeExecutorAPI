import asyncio
import contextlib
import time
import aiohttp
from tests.client import new_session
from tests.conftest import Config, acceptance


@acceptance(group="sweep", timeout=300.0)
async def test_idle_session_expiry(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    """An idle session is swept; one that is being used is not.

    Expiry is what keeps abandoned sessions from holding capacity forever. It is keyed on last
    use, so the second half matters as much as the first - a sweep that ignored activity would
    delete sessions out from under callers who are still working.
    """
    idle = await new_session(client, api_url)
    active = await new_session(client, api_url)
    print(f"Created an idle session ({idle}) and one that will be kept busy ({active})")

    deadline = time.monotonic() + cfg.inactivity_timeout + cfg.sweep_interval * 2 + 5
    try:
        while time.monotonic() < deadline:
            await asyncio.sleep(max(1.0, cfg.inactivity_timeout / 4))
            async with client.get(f"{api_url}/sessions/{active}/files/") as response:
                assert response.status == 200, (
                    f"The session being kept busy was swept anyway: {response.status} -- expiry "
                    "must be keyed on last use, and every request updates it"
                )
        print(f"The active session survived {cfg.inactivity_timeout + cfg.sweep_interval * 2 + 5}s "
              "of being touched (as expected)")

        async with client.get(f"{api_url}/sessions/{idle}/files/") as response:
            status = response.status
        assert status == 404, (
            f"Expected the idle session to be swept after --inactivity-timeout "
            f"({cfg.inactivity_timeout}s) plus a sweep interval, got {status} -- the server's "
            "SESSION_INACTIVITY_TIMEOUT_SECONDS may differ from --inactivity-timeout"
        )
        print("The idle session was swept (as expected)")
    finally:
        for session_id in (idle, active):
            with contextlib.suppress(aiohttp.ClientError):
                await client.delete(f"{api_url}/sessions/{session_id}")
