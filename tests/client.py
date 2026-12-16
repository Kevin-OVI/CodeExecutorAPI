"""The client side of the suite: how a test talks to a *running* server.

Nothing here imports the API, which is what lets the tests cover what only exists once
podman, the bind mount and the XFS quota are real - a symlink escape, an OOM kill, a quota
refusal.
"""

import contextlib
import json
import re
import subprocess
from typing import AsyncIterator, Sequence

import aiohttp

# Code runs attached to a PTY, so runtimes treat stdout as a terminal and may colourise it
# (Node renders booleans in yellow, for instance). That is intended - the sandbox ships
# lolcat and cmatrix - so assertions on output have to look past the escape sequences.
#
# Colour (SGR) is not the only thing that arrives: `dotnet` emits keypad-mode sequences
# (\x1b[?1h\x1b=) around its output, so this matches any CSI sequence and the two-character
# escapes, not just \x1b[...m.
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|[=>])")


def plain(text: str) -> str:
    """Strip terminal escapes and fold CRLF.

    The PTY turns every newline into CRLF and only the trailing one is stripped server side,
    so multi-line output compared as a whole would never match without this.
    """
    return _ANSI_ESCAPE.sub("", text).replace("\r\n", "\n")


async def execute(
        session: aiohttp.ClientSession,
        api_url: str,
        language: str,
        code: str,
        *,
        session_id: str | None = None,
        attachments: dict[str, bytes] | None = None,
        internet_access: bool | None = None,
        output_files_mode: str | None = None,
        expected_status: int = 200,
) -> dict | None:
    form = aiohttp.FormData(default_to_multipart=True)
    form.add_field("language", language)
    form.add_field("code", code)
    # Only sent when a test asks for it: omitting the field is the default the API documents,
    # and every other test should exercise exactly that.
    if internet_access is not None:
        form.add_field("internet_access", "true" if internet_access else "false")
    if output_files_mode is not None:
        form.add_field("output_files_mode", output_files_mode)
    for filename, content in (attachments or {}).items():
        form.add_field("attachments", content, filename=filename, content_type="application/octet-stream")

    url = f"{api_url}/sessions/{session_id}/execute" if session_id is not None else f"{api_url}/execute"
    async with session.post(url, data=form) as response:
        if response.status != expected_status:
            body = await response.text()
            raise RuntimeError(f"{url} expected status {expected_status}, got {response.status}: {body}")
        if response.status != 200:
            return None

        reader = aiohttp.MultipartReader.from_response(response)
        result = None
        files = {}
        async for part in reader:
            if part.headers.get(aiohttp.hdrs.CONTENT_TYPE) == "application/json":
                result = json.loads(await part.read(decode=False))
            else:
                # part.filename resolves the RFC 5987 `filename*` parameter when one is present
                # and the plain `filename` otherwise, so an attachment arrives as its exact
                # file name (execute attachments are output-directory files presented bare).
                files[part.filename] = await part.read(decode=False)
        result["files"] = files
        return result


async def new_session(session: aiohttp.ClientSession, api_url: str) -> str:
    async with session.post(f"{api_url}/sessions") as response:
        assert response.status == 200, f"POST /sessions failed: {response.status}"
        return (await response.json())["session_id"]


@contextlib.asynccontextmanager
async def owned_sessions(
        session: aiohttp.ClientSession, api_url: str, count: int = 1,
) -> AsyncIterator[list[str]]:
    """Create `count` sessions and delete them all, whatever happens in between.

    The `session_id` fixture wraps every test in this, so a test body never creates or
    destroys a session of its own and a failed assertion still frees what it was given. A
    cleanup DELETE that fails only warns: turning it into a failure would blame this test for
    a broken DELETE, which `test_session_deletion` covers directly.
    """
    session_ids: list[str] = []
    try:
        for _ in range(count):
            session_ids.append(await new_session(session, api_url))
        yield session_ids
    finally:
        for session_id in reversed(session_ids):
            try:
                async with session.delete(f"{api_url}/sessions/{session_id}") as response:
                    if response.status not in (204, 404):
                        print(f"WARNING: cleanup DELETE {session_id} -> {response.status}")
            except aiohttp.ClientError as exc:
                print(f"WARNING: cleanup DELETE {session_id} raised {exc!r}")


async def post_raw(
        session: aiohttp.ClientSession, url: str, body: bytes, content_type: str,
) -> tuple[int, str]:
    """POST a hand-rolled body, for shapes aiohttp.FormData will not produce."""
    async with session.post(url, data=body, headers={aiohttp.hdrs.CONTENT_TYPE: content_type}) as response:
        return response.status, (await response.text())[:200]


_RAW_BOUNDARY = "harnessboundaryLQ8x3f"


def raw_multipart(parts: Sequence[tuple[str, str | None, bytes]]) -> tuple[bytes, str]:
    """Build a multipart body by hand, as (body, content_type).

    aiohttp's FormData cannot express two of the shapes worth testing: it substitutes the
    field name when a bytes value is given no filename, and it percent-encodes a filename
    into the RFC 5987 parameter, which turns "../escape.txt" into the harmless literal name
    "..%2Fescape.txt". Both are sensible client behaviour and both hide what the server would
    do with the raw thing, so these bodies are assembled directly.
    """
    chunks = []
    for name, filename, content in parts:
        disposition = f'form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        chunks.append(
            f"--{_RAW_BOUNDARY}\r\nContent-Disposition: {disposition}\r\n\r\n".encode()
            + content + b"\r\n"
        )
    chunks.append(f"--{_RAW_BOUNDARY}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={_RAW_BOUNDARY}"


def podman_managed_containers() -> list[str]:
    output = subprocess.run(
        ["podman", "ps", "-a", "--filter", "label=code_executor_api.managed=true",
         "--format", "{{.Names}} {{.Status}}"],
        capture_output=True, text=True, timeout=30,
    )
    return [line for line in output.stdout.splitlines() if line.strip()]
