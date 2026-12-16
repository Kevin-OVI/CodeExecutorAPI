import aiohttp
from tests.client import execute, plain
from tests.conftest import Config, acceptance


@acceptance(group="timeout", timeout=300.0)
async def test_execution_timeout(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A run that overruns EXECUTION_TIMEOUT is cut off, and everything it managed is kept.

    The timeout is the only bound on a program that never finishes, so what it does with the
    work already done matters: output already printed and files already written are real
    results, and throwing them away would make a timeout far less diagnosable than it needs
    to be.
    """
    result = await execute(
        client, api_url, "python",
        "import sys, time\n"
        "open('output/written_before_timeout.txt', 'w').write('partial work')\n"
        "print('printed before the timeout', flush=True)\n"
        f"time.sleep({cfg.execution_timeout * 4 + 10})\n"
        "print('this line is never reached')",
        session_id=session_id,
    )
    output = plain(result["output"])
    print(f"Timeout probe: timed_out={result['timed_out']} return_code={result['return_code']} "
          f"execution_time={result['execution_time']:.1f}s files={sorted(result['files'])}")

    assert result["timed_out"] is True, (
        f"A run sleeping well past --execution-timeout ({cfg.execution_timeout}s) was not marked "
        f"timed out: {result!r} -- the server's EXECUTION_TIMEOUT may differ from --execution-timeout"
    )
    assert result["return_code"] == -1, (
        f"Expected return_code -1 for a timed-out run, got {result['return_code']}"
    )
    assert result["execution_time"] >= cfg.execution_timeout, (
        f"execution_time {result['execution_time']:.1f}s is below the timeout it hit"
    )
    assert "printed before the timeout" in output, (
        f"Output produced before the timeout was discarded: {output!r}"
    )
    assert "never reached" not in output, f"The run continued past its timeout: {output!r}"
    assert result["files"].get("written_before_timeout.txt") == b"partial work", (
        f"Files written before the timeout were not collected: {sorted(result['files'])}"
    )
    print("Timed-out run: partial output and partial files both preserved (as expected)")

    result = await execute(client, api_url, "bash", "echo still-alive", session_id=session_id)
    assert result["return_code"] == 0 and "still-alive" in plain(result["output"]), (
        f"The session was left unusable after a timeout: {result!r}"
    )
    print("The session still executes normally after a timeout (as expected)")
