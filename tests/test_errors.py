import aiohttp
from yarl import URL
from tests.client import execute, new_session, post_raw, raw_multipart
from tests.conftest import Config, acceptance


@acceptance(group="errors")
async def test_rejected_execute_leaves_no_attachment(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    await execute(
        client, api_url, "not-a-real-language", "irrelevant",
        session_id=session_id, attachments={"should_not_persist.txt": b"should not persist"},
        expected_status=400,
    )
    print("Execute with bad language + attachment -> 400 (as expected)")

    async with client.get(f"{api_url}/sessions/{session_id}/files/should_not_persist.txt") as response:
        assert response.status == 404, (
            f"Expected the attachment from a rejected execute request to be absent, got {response.status}"
        )
    print("GET attachment from rejected execute -> 404 (as expected, nothing was left behind)")


@acceptance(group="errors")
async def test_execute_field_validation(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Every malformed /execute request is rejected as invalid input, not as a server error.

    The README's error table promises 400 for invalid input, and each of these is invalid
    input. They are grouped because they share one property worth checking together: a
    rejected request must never start a container.
    """
    url = f"{api_url}/sessions/{session_id}/execute"

    def form(**parts) -> aiohttp.FormData:
        data = aiohttp.FormData(default_to_multipart=True)
        for name, value in parts.items():
            data.add_field(name, value)
        return data

    cases: list[tuple[str, aiohttp.FormData]] = []

    unknown_field = form(language="python", code="print(1)")
    unknown_field.add_field("surprise", "unexpected")
    cases.append(("an unknown multipart field", unknown_field))

    cases.append(("a missing language field", form(code="print(1)")))
    cases.append(("a missing code field", form(language="python")))
    cases.append(("an internet_access value that is not a boolean",
                  form(language="python", code="print(1)", internet_access="maybe")))
    cases.append(("an output_files_mode value that is not one of none/filenames/full",
                  form(language="python", code="print(1)", output_files_mode="contents")))
    cases.append(("a NUL byte in code", form(language="python", code="print('a\x00b')")))

    failures = []
    for description, data in cases:
        async with client.post(url, data=data) as response:
            status, body = response.status, (await response.text())[:160]
        print(f"Execute with {description} -> {status} {body!r}")
        if status != 400:
            failures.append(f"{description}: expected 400, got {status} ({body!r})")

    # These two have to go on the wire by hand: FormData would substitute the field name for
    # the missing filename, and would percent-encode the traversal into a harmless literal.
    raw_cases = [
        ("an attachments part with no filename",
         [("language", None, b"python"), ("code", None, b"print(1)"),
          ("attachments", None, b"no filename on this part")]),
        ("an attachment escaping the session root",
         [("language", None, b"python"), ("code", None, b"print(1)"),
          ("attachments", "../escape.txt", b"escape")]),
        ("an attachment escaping through a subdirectory",
         [("language", None, b"python"), ("code", None, b"print(1)"),
          ("attachments", "a/../../outside.txt", b"escape")]),
    ]
    for description, parts in raw_cases:
        body_bytes, content_type = raw_multipart(parts)
        status, body = await post_raw(client, url, body_bytes, content_type)
        print(f"Execute with {description} -> {status} {body!r}")
        if status != 400:
            failures.append(f"{description}: expected 400, got {status} ({body!r})")

    assert not failures, (
        "Malformed /execute requests that were not rejected with 400:\n  " + "\n  ".join(failures)
    )
    print("All malformed /execute requests -> 400 (as expected)")


@acceptance(group="errors")
async def test_execute_oversized_code(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Code past MAX_CODE_LENGTH is refused, and the attachment sent with it is discarded.

    The size cap has to fire while the multipart stream is still being read, which is exactly
    when an earlier attachment part has already been staged - so this is the case that proves
    the staging cleanup runs on the size-limit path too, not just on validation failures.
    """
    data = aiohttp.FormData(default_to_multipart=True)
    data.add_field("attachments", b"should not persist", filename="oversized_probe.txt",
                   content_type="application/octet-stream")
    data.add_field("language", "python")
    data.add_field("code", "#" + "x" * (cfg.max_code_length + 4096))

    async with client.post(f"{api_url}/sessions/{session_id}/execute", data=data) as response:
        status, body = response.status, (await response.text())[:160]
    print(f"Execute with code past MAX_CODE_LENGTH -> {status} {body!r}")
    assert status == 413, (
        f"Expected 413 for code past --max-code-length ({cfg.max_code_length}), got {status}: {body!r} -- "
        "the server's MAX_CODE_LENGTH may differ from --max-code-length"
    )

    async with client.get(f"{api_url}/sessions/{session_id}/files/oversized_probe.txt") as response:
        assert response.status == 404, (
            f"The attachment from an oversized request was left behind: {response.status}"
        )
    print("GET the attachment from the oversized request -> 404 (as expected, nothing left behind)")


@acceptance(group="errors")
async def test_execute_malformed_body(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A body that is not usable multipart is invalid input, so it must be a 400.

    Neither shape reaches any of the API's own validation: both blow up inside aiohttp's
    multipart reader while the request is still being parsed. That is what makes them worth
    checking - an uncaught parser exception becomes a 500, which tells a client that the
    server is broken rather than that the request was.
    """
    url = f"{api_url}/sessions/{session_id}/execute"
    failures = []

    status, body = await post_raw(client, url, b'{"language": "python", "code": "print(1)"}',
                                   "application/json")
    print(f"Execute with a JSON body -> {status} {body!r}")
    if status != 400:
        failures.append(f"a non-multipart (application/json) body: expected 400, got {status} ({body!r})")

    status, body = await post_raw(client, url, b"--nope\r\nContent-Disposition: form-data\r\n\r\nx\r\n--nope--\r\n",
                                   "multipart/form-data")
    print(f"Execute with multipart but no boundary parameter -> {status} {body!r}")
    if status != 400:
        failures.append(f"multipart/form-data with no boundary: expected 400, got {status} ({body!r})")

    assert not failures, (
        "Unusable /execute bodies that were not rejected with 400:\n  " + "\n  ".join(failures)
        + "\n  (a 500 here means the multipart parser's exception escaped the handler's except chain)"
    )


@acceptance(group="errors")
async def test_execute_oversized_language(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """An absurdly long `language` is an unsupported language, so it is a 400.

    The field is read through a 64-byte cap, which is a sensible guard, but overrunning it
    describes the same condition as any other unknown language: the README's error table
    calls that 400 invalid input, not a request-size problem.
    """
    data = aiohttp.FormData(default_to_multipart=True)
    data.add_field("language", "p" * 512)
    data.add_field("code", "print(1)")
    async with client.post(f"{api_url}/sessions/{session_id}/execute", data=data) as response:
        status, body = response.status, (await response.text())[:160]
    print(f"Execute with a 512-byte language field -> {status} {body!r}")
    assert status == 400, (
        f"Expected 400 for an over-long language (it names no supported language), got {status}: {body!r} -- "
        "the 64-byte read cap fires before the language is validated, turning a bad-language "
        "error into a request-size error"
    )


@acceptance(group="errors")
async def test_nul_byte_in_path(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A NUL byte in a sub_path is an invalid path, so it is a 400.

    Code is already checked for NUL bytes before it is passed to the container; a path is not,
    and a NUL cannot survive the syscall that would open it. The README's error table calls an
    invalid path 400.
    """
    failures = []

    url = URL(f"{api_url}/sessions/{session_id}/files/bad%00name.txt", encoded=True)
    async with client.put(url, data=b"x") as response:
        status, body = response.status, (await response.text())[:160]
    print(f"PUT a path containing a NUL byte -> {status} {body!r}")
    if status != 400:
        failures.append(f"PUT with a NUL in the path: expected 400, got {status} ({body!r})")

    async with client.get(url) as response:
        status, body = response.status, (await response.text())[:160]
    print(f"GET a path containing a NUL byte -> {status} {body!r}")
    if status not in (400, 404):
        failures.append(f"GET with a NUL in the path: expected 400 or 404, got {status} ({body!r})")

    # Sent raw: aiohttp refuses to serialise a NUL into a header client-side, which is the
    # right call for a client but means FormData cannot pose the question to the server.
    body_bytes, content_type = raw_multipart([
        ("language", None, b"python"), ("code", None, b"print(1)"),
        ("attachments", "bad\x00name.txt", b"x"),
    ])
    status, body = await post_raw(
        client, f"{api_url}/sessions/{session_id}/execute", body_bytes, content_type)
    print(f"Execute with a NUL in an attachment filename -> {status} {body!r}")
    if status != 400:
        failures.append(f"an attachment filename with a NUL: expected 400, got {status} ({body!r})")

    assert not failures, (
        "NUL bytes in a path were not rejected as invalid input:\n  " + "\n  ".join(failures)
        + "\n  (a 500 means os.open's ValueError escaped the handler, which catches only OSError)"
    )


@acceptance(group="errors")
async def test_session_seed_validation(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    """A rejected seeded-session create leaves no session behind.

    Seeding happens after the session already exists, so every failure path has to undo that
    creation - otherwise a client that sends a bad seed burns a MAX_SESSIONS slot it never got
    to use, and only the inactivity sweep would ever give it back.
    """
    async with client.get(f"{api_url}/health") as response:
        assert response.status == 200, "server went away"

    failures = []
    # Raw bodies again: FormData cannot omit a filename, nor send an un-encoded traversal.
    for description, filename in (("a seed part with no filename", None),
                                  ("a seed filename escaping the root", "../escape.txt")):
        body_bytes, content_type = raw_multipart([("seed", filename, b"seed content")])
        status, body = await post_raw(client, f"{api_url}/sessions", body_bytes, content_type)
        print(f"POST /sessions with {description} -> {status} {body!r}")
        if status != 400:
            failures.append(f"{description}: expected 400, got {status} ({body!r})")

    # The slots those attempts would have consumed must be free again: if they leaked, this
    # create eventually starts failing with 503 rather than returning an id.
    probe = await new_session(client, api_url)
    async with client.delete(f"{api_url}/sessions/{probe}") as response:
        assert response.status == 204, f"cleanup DELETE failed: {response.status}"
    print("A session can still be created afterwards (as expected, no slot leaked)")

    assert not failures, (
        "Rejected seeded-session creates that did not return 400:\n  " + "\n  ".join(failures)
    )


@acceptance(group="errors")
async def test_error_cases(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    async with client.get(f"{api_url}/sessions/does-not-exist/files/hello.txt") as response:
        assert response.status == 404, f"Expected 404 for unknown session, got {response.status}"
    print("GET file on unknown session -> 404 (as expected)")

    async with client.delete(f"{api_url}/sessions/does-not-exist") as response:
        assert response.status == 404, f"Expected 404 deleting unknown session, got {response.status}"
    print("DELETE unknown session -> 404 (as expected)")

    await execute(client, api_url, "cobol", "print", session_id=session_id, expected_status=400)
    print("Execute with unsupported language -> 400 (as expected)")

    traversal_url = URL(f"{api_url}/sessions/{session_id}/files/%2e%2e/outside.txt", encoded=True)
    async with client.get(traversal_url) as response:
        assert response.status == 400, f"Expected 400 for path traversal, got {response.status}"
    print("GET path escaping session root -> 400 (as expected)")
