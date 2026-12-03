import aiohttp
from tests.conftest import Config, acceptance


@acceptance(group="fsize", heavy=True, timeout=300.0)
async def test_per_file_size_cap(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A single file larger than CONTAINER_ULIMIT_FSIZE is refused, and nothing is damaged.

    This is the userspace half of the per-file cap - it mirrors the RLIMIT_FSIZE the container
    itself runs under, so a file the API accepts is one executed code could also have written.
    """
    files = f"{api_url}/sessions/{session_id}/files"
    async with client.put(f"{files}/keeper.txt", data=b"must survive") as response:
        assert response.status == 204, f"PUT keeper.txt failed: {response.status}"

    oversized = b"x" * (cfg.max_file_size + 65536)
    async with client.put(f"{files}/toobig.bin", data=oversized) as response:
        status, body = response.status, (await response.text())[:160]
    print(f"PUT {len(oversized)} bytes against a --max-file-size of {cfg.max_file_size} -> {status} {body!r}")
    assert status == 413, (
        f"Expected 413 for a file past --max-file-size ({cfg.max_file_size}), got {status}: {body!r} "
        "-- the server's CONTAINER_ULIMIT_FSIZE may differ from --max-file-size"
    )

    async with client.get(f"{files}/toobig.bin") as response:
        assert response.status == 404, f"The refused upload was left behind: {response.status}"
    print("GET the refused upload -> 404 (as expected, nothing left behind)")

    # And overwriting an existing file with an oversized body must not destroy it.
    async with client.put(f"{files}/keeper.txt", data=oversized) as response:
        assert response.status == 413, f"Expected 413 overwriting with an oversized body, got {response.status}"
    async with client.get(f"{files}/keeper.txt") as response:
        assert response.status == 200, f"The original file vanished: {response.status}"
        content = await response.read()
    assert content == b"must survive", (
        f"A refused overwrite damaged the original file: {content[:64]!r} -- the body is supposed "
        "to stage to a temp file and only be renamed into place once it is whole"
    )
    print("A refused overwrite left the original byte-identical (as expected)")
