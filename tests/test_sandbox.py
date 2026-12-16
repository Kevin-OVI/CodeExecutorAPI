import aiohttp
from tests.client import execute, plain
from tests.conftest import Config, acceptance


@acceptance(group="sandbox")
async def test_symlink_attachment_excluded(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    result = await execute(
        client, api_url, "python", "import os\nos.symlink('/etc/passwd', 'output/leak')\nprint('linked')",
        session_id=session_id,
    )
    print(f"Execute symlink creation: output={result['output']!r} files={list(result['files'])}")
    assert "leak" not in result["files"], "a symlink was exposed as an execute attachment"

    async with client.get(f"{api_url}/sessions/{session_id}/files/output/leak") as response:
        assert response.status == 404, f"Expected 404 reading a symlink, got {response.status}"
    print("GET symlinked file -> 404 (symlink not followed, as expected)")


@acceptance(group="sandbox")
async def test_symlink_directory_escape_blocked(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    result = await execute(
        client, api_url, "python", "import os\nos.symlink('/tmp', 'escapedir')\nprint('linked dir')",
        session_id=session_id,
    )
    print(f"Execute symlinked-directory creation: output={result['output']!r} files={list(result['files'])}")

    async with client.get(f"{api_url}/sessions/{session_id}/files/escapedir/whatever.txt") as response:
        assert response.status == 404, f"Expected 404 reading through a symlinked directory, got {response.status}"
    print("GET through symlinked directory -> 404 (as expected)")

    async with client.put(f"{api_url}/sessions/{session_id}/files/escapedir/pwned.txt", data=b"pwned") as response:
        assert response.status == 400, f"Expected 400 writing through a symlinked directory, got {response.status}"
    print("PUT through symlinked directory -> 400 (as expected)")


@acceptance(group="sandbox")
async def test_readonly_root_filesystem(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    result = await execute(client, api_url, "bash", "touch /pwned.txt", session_id=session_id)
    print(f"Write outside /app: output={result['output']!r} return_code={result['return_code']}")
    assert result["return_code"] != 0, "Writing outside the mounted /app directory unexpectedly succeeded"
    assert "read-only" in result["output"].lower(), f"Unexpected failure mode: {result['output']!r}"


@acceptance(group="sandbox")
async def test_container_uid_is_subordinate(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """The container user is not mapped onto the service account on its own.

    Containers run in podman's default rootless user namespace, where CONTAINER_USER_ID falls in
    the service account's subordinate range along with every other non-zero id, so code that
    escapes the container lands on a uid that owns nothing on the host but session files. A
    `--userns=keep-id:uid=...` mapping shows up in /proc/self/uid_map as a line mapping exactly
    that one id (`4000 4100 1`), which hands the service account's identity to executed code.
    """
    result = await execute(
        client, api_url, "bash", "id -u && cat /proc/self/uid_map", session_id=session_id,
    )
    output = plain(result["output"])
    print(f"uid and uid_map inside the container: {output!r}")
    assert result["return_code"] == 0, f"Reading the uid map failed: {output!r}"
    first, *map_lines = output.strip().splitlines()
    uid = int(first)
    mappings = [line.split() for line in map_lines if line.strip()]
    assert mappings, f"/proc/self/uid_map is empty: {output!r}"
    single = [line for line in mappings if int(line[0]) == uid and int(line[2]) == 1]
    assert not single, (
        f"/proc/self/uid_map maps the container uid {uid} on its own ({' '.join(single[0])}), the "
        "shape --userns=keep-id produces: executed code runs as the host service account. "
        "podman_executor.py must not pass --userns"
    )
    print(f"Container uid {uid} is mapped as part of a range, not on its own (as expected)")


@acceptance(group="sandbox", heavy=True, timeout=180.0)
async def test_memory_limit(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Allocating past MAX_MEMORY kills the run promptly; it does not hang until the timeout.

    Swap is disabled alongside the limit (--memory-swap equals --memory), which is what makes
    this fail fast instead of thrashing. A run that merely timed out would still be contained,
    but it would hold an execution slot for EXECUTION_TIMEOUT and hide the real cause.
    """
    result = await execute(
        client, api_url, "python",
        "buf = bytearray()\n"
        "while True:\n"
        "    buf.extend(b'x' * (16 * 1024 * 1024))\n"
        "    print(len(buf) // (1024 * 1024), 'MiB', flush=True)",
        session_id=session_id,
    )
    output = plain(result["output"])
    reached = [int(line.split()[0]) for line in output.split("\n") if line.strip().endswith("MiB")]
    print(f"Memory probe: return_code={result['return_code']} timed_out={result['timed_out']} "
          f"high water {max(reached, default=0)}MiB")

    assert result["return_code"] != 0, (
        f"An unbounded allocation completed successfully, so MAX_MEMORY is not being enforced: {output[-200:]!r}"
    )
    assert not result["timed_out"], (
        "An unbounded allocation ran until EXECUTION_TIMEOUT instead of being killed -- with "
        "--memory-swap equal to --memory it should die as soon as it hits the cap"
    )
    print("Allocating past MAX_MEMORY -> killed, not timed out (as expected)")


@acceptance(group="sandbox", heavy=True, timeout=180.0)
async def test_pids_limit(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Process creation is capped, and the session still works afterwards.

    The cap is what stops a fork bomb from taking the host down with it. Equally important is
    the second half: hitting it must be an ordinary failed run, not something that leaves the
    session or the API wedged.
    """
    attempts = cfg.container_pids_limit * 4
    result = await execute(
        client, api_url, "python",
        "import subprocess\n"
        "children = []\n"
        "try:\n"
        f"    for _ in range({attempts}):\n"
        "        children.append(subprocess.Popen(['sleep', '60']))\n"
        "except Exception as exc:\n"
        "    print('blocked after', len(children), type(exc).__name__)\n"
        "else:\n"
        "    print('spawned all', len(children))\n"
        "finally:\n"
        "    for child in children:\n"
        "        child.kill()",
        session_id=session_id,
    )
    output = plain(result["output"])
    print(f"Pids probe: return_code={result['return_code']} output={output.strip()[:160]!r}")
    assert "blocked after" in output, (
        f"Spawning {attempts} processes was not refused, so CONTAINER_PIDS_LIMIT "
        f"(--container-pids-limit {cfg.container_pids_limit}) is not being enforced: {output!r}"
    )
    spawned = int(output.split("blocked after")[1].split()[0])
    assert spawned <= cfg.container_pids_limit, (
        f"Process creation was capped at {spawned}, above the configured limit of "
        f"{cfg.container_pids_limit}"
    )
    print(f"Process creation blocked after {spawned} children, at or under the limit (as expected)")

    result = await execute(client, api_url, "bash", "echo still-alive", session_id=session_id)
    assert result["return_code"] == 0 and "still-alive" in plain(result["output"]), (
        f"The session was left unusable after hitting the pids limit: {result}"
    )
    print("The session still executes normally afterwards (as expected)")


@acceptance(group="sandbox")
async def test_open_files_limit(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """The container runs under the configured RLIMIT_NOFILE, soft and hard alike."""
    result = await execute(
        client, api_url, "python",
        "import resource\nprint(*resource.getrlimit(resource.RLIMIT_NOFILE))",
        session_id=session_id,
    )
    output = plain(result["output"]).strip()
    print(f"RLIMIT_NOFILE inside the container: {output!r}")
    assert result["return_code"] == 0, f"Reading RLIMIT_NOFILE failed: {output!r}"
    soft, hard = (int(value) for value in output.split())
    assert soft == hard == cfg.container_ulimit_nofile, (
        f"Expected RLIMIT_NOFILE {cfg.container_ulimit_nofile}:{cfg.container_ulimit_nofile}, got "
        f"{soft}:{hard} -- the server's CONTAINER_ULIMIT_NOFILE may differ from "
        "--container-ulimit-nofile"
    )
    print("RLIMIT_NOFILE matches the configured limit, soft and hard (as expected)")


@acceptance(group="sandbox", heavy=True, timeout=180.0)
async def test_output_truncation(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Output past MAX_OUTPUT_SIZE is truncated, and the run still succeeds.

    Truncating rather than failing is the point: a program that prints too much has not done
    anything wrong, and its exit status and its files still matter.
    """
    target_mib = cfg.max_output_size // (1024 * 1024) + 8
    result = await execute(
        client, api_url, "python",
        "import sys\n"
        f"chunk = 'x' * (1024 * 1024)\nfor _ in range({target_mib}):\n    sys.stdout.write(chunk)\n"
        "sys.stdout.flush()\n"
        "open('output/finished.txt', 'w').write('the run still completed')",
        session_id=session_id,
    )
    print(f"Output probe: wrote {target_mib}MiB, got back {len(result['output'])} bytes, "
          f"return_code={result['return_code']} timed_out={result['timed_out']}")

    assert result["return_code"] == 0, f"A noisy run should still succeed: {result['output'][-200:]!r}"
    assert not result["timed_out"], "A noisy run should not hit the execution timeout"
    assert len(result["output"]) <= cfg.max_output_size, (
        f"Output was not truncated: got {len(result['output'])} bytes against a "
        f"--max-output-size of {cfg.max_output_size}"
    )
    assert result["files"].get("finished.txt") == b"the run still completed", (
        f"The run's files must survive output truncation: {sorted(result['files'])}"
    )
    print(f"Output truncated to {len(result['output'])} bytes, run and files intact (as expected)")
