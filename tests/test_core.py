import asyncio
import contextlib
import aiohttp
from yarl import URL
from tests.client import execute, new_session, plain
from tests.conftest import Config, acceptance


@acceptance(group="core")
async def test_health(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    async with client.get(f"{api_url}/health") as response:
        assert response.status == 200, f"/health failed: {response.status}"
        data = await response.json()
        assert data.get("status") == "ok", f"Unexpected /health payload: {data!r}"
    print("GET /health -> 200 ok")


@acceptance(group="core")
async def test_seeded_session(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    form = aiohttp.FormData(default_to_multipart=True)
    form.add_field("seed.txt", b"seeded content", filename="seed.txt", content_type="application/octet-stream")
    async with client.post(f"{api_url}/sessions", data=form) as response:
        assert response.status == 200, f"Seeded session create failed: {response.status}"
        data = await response.json()
        session_id = data["session_id"]
    print(f"Created seeded session: {session_id}")

    try:
        async with client.get(f"{api_url}/sessions/{session_id}/files/seed.txt") as response:
            assert response.status == 200, f"GET seed.txt failed: {response.status}"
            content = await response.read()
            assert content == b"seeded content", f"Unexpected seeded content: {content!r}"
        print(f"GET seed.txt -> {content!r}")
    finally:
        async with client.delete(f"{api_url}/sessions/{session_id}") as response:
            assert response.status == 204, f"DELETE seeded session failed: {response.status}"


@acceptance(group="core")
async def test_file_lifecycle(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    async with client.put(f"{api_url}/sessions/{session_id}/files/hello.txt", data=b"hello world") as response:
        assert response.status == 204, f"PUT failed: {response.status}"
    print("PUT hello.txt -> 204")

    async with client.get(f"{api_url}/sessions/{session_id}/files/hello.txt") as response:
        assert response.status == 200, f"GET failed: {response.status}"
        content = await response.read()
        assert content == b"hello world", f"Unexpected content: {content!r}"
    print(f"GET hello.txt -> {content!r}")

    async with client.delete(f"{api_url}/sessions/{session_id}/files/hello.txt") as response:
        assert response.status == 204, f"DELETE file failed: {response.status}"
    print("DELETE hello.txt -> 204")

    async with client.get(f"{api_url}/sessions/{session_id}/files/hello.txt") as response:
        assert response.status == 404, f"Expected 404 after file deletion, got {response.status}"
    print("GET hello.txt after delete -> 404 (as expected)")


@acceptance(group="core")
async def test_session_deletion(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    session_id = await new_session(client, api_url)
    async with client.put(f"{api_url}/sessions/{session_id}/files/hello.txt", data=b"hello world") as response:
        assert response.status == 204, f"PUT failed: {response.status}"

    async with client.delete(f"{api_url}/sessions/{session_id}") as response:
        assert response.status == 204, f"DELETE session failed: {response.status}"
    print("DELETE session -> 204")

    async with client.get(f"{api_url}/sessions/{session_id}/files/hello.txt") as response:
        assert response.status == 404, f"Expected 404 after session deletion, got {response.status}"
    print("GET after delete -> 404 (as expected)")


@acceptance(group="core")
async def test_execute_persistence(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A session keeps its directory across executions; its output directory does not.

    What a run leaves at the session root is there for the next one to read, while `output`
    is emptied before every run, so its files describe the run that just finished.
    """
    async with client.put(f"{api_url}/sessions/{session_id}/files/hello.txt", data=b"hello world") as response:
        assert response.status == 204, f"PUT hello.txt (fixture) failed: {response.status}"

    result = await execute(
        client, api_url, "python",
        "with open('hello.txt') as f:\n    data = f.read()\n"
        "with open('output/upper.txt', 'w') as f:\n    f.write(data.upper())\nprint('done')",
        session_id=session_id,
    )
    print(f"Execute #1: output={result['output']!r} return_code={result['return_code']} "
          f"files={list(result['files'])}")
    assert result["files"].get("upper.txt") == b"HELLO WORLD", "output/upper.txt was not returned as a result"

    result = await execute(
        client, api_url, "python",
        "with open('hello.txt') as f:\n    data = f.read()\nprint('read', data)",
        session_id=session_id,
    )
    print(f"Execute #2: output={result['output']!r} files={list(result['files'])}")
    assert result["return_code"] == 0, f"Reading the session file in a second run failed: {result['output']!r}"
    assert "hello world" in result["output"], f"The session file did not survive the first run: {result['output']!r}"
    assert "deleted_files" not in result, "deleted_files must be gone from the response JSON"
    assert result["files"] == {}, "A previous run's output file must not come back on the next one"

    async with client.get(f"{api_url}/sessions/{session_id}/files/output/upper.txt") as response:
        assert response.status == 404, f"Expected 404 for a previous run's output file, got {response.status}"
    print("The previous run's output file is gone from the session and the results (as expected)")


@acceptance(group="core")
async def test_execute_attachments(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    result = await execute(
        client, api_url, "bash", "cat attached.txt | tr a-z A-Z > output/attached_upper.txt",
        session_id=session_id, attachments={"attached.txt": b"attach me"},
    )
    print(f"Execute with attachment: output={result['output']!r} files={list(result['files'])}")
    assert result["files"].get("attached_upper.txt") == b"ATTACH ME", "attachment was not processed correctly"
    assert "attached.txt" not in result["files"], "An input attachment must not come back as a result"

    async with client.get(f"{api_url}/sessions/{session_id}/files/attached.txt") as response:
        assert response.status == 200, f"GET attached.txt failed: {response.status}"
        content = await response.read()
        assert content == b"attach me", f"Unexpected attached.txt content: {content!r}"
    print("GET attached.txt -> matches uploaded attachment")


@acceptance(group="core")
async def test_code_can_use_uploads(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A file PUT into a new subdirectory is readable and writable by executed code.

    The API's file helper creates the upload and its missing parents owned by CONTAINER_USER_ID,
    so the code can append to the file and add entries next to it, and the API reads the
    result back.
    """
    async with client.put(f"{api_url}/sessions/{session_id}/files/uploads/nested/data.txt", data=b"uploaded\n") as response:
        assert response.status == 204, f"PUT uploads/nested/data.txt failed: {response.status}"
    print("PUT uploads/nested/data.txt -> 204")

    result = await execute(
        client, api_url, "bash",
        "cat uploads/nested/data.txt && echo appended >> uploads/nested/data.txt "
        "&& echo sibling > uploads/nested/sibling.txt && echo written",
        session_id=session_id,
    )
    output = plain(result["output"])
    print(f"Use the upload from code: output={output!r} return_code={result['return_code']} "
          f"files={list(result['files'])}")
    assert result["return_code"] == 0, (
        f"Executed code could not read and write an uploaded file and its directory: {output!r} "
        "-- uploads must be owned by the container user"
    )
    assert output.startswith("uploaded\n"), f"Executed code read unexpected content: {output!r}"
    assert result["files"] == {} and result["omitted_files"] == [], (
        f"Files outside the output directory must not come back as results: {result['files']}"
    )

    async with client.get(f"{api_url}/sessions/{session_id}/files/uploads/nested/data.txt") as response:
        assert response.status == 200, f"GET uploads/nested/data.txt failed: {response.status}"
        content = await response.read()
    assert content == b"uploaded\nappended\n", f"Unexpected content after the append: {content!r}"
    print("GET uploads/nested/data.txt -> includes the line executed code appended (as expected)")


@acceptance(group="core")
async def test_api_can_use_code_files(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """What executed code creates privately is still attached, listed, read and deleted by the API.

    The code creates a 0700 directory holding a 0600 file, and a 0600 file directly in the
    output directory. All are owned by CONTAINER_USER_ID, which on the host is not the service
    account, so the API only reaches them through its file helper.
    """
    result = await execute(
        client, api_url, "bash",
        "mkdir -m 0700 private && echo secret > private/secret.txt && chmod 0600 private/secret.txt "
        "&& echo hidden > output/secret.txt && chmod 0600 output/secret.txt "
        "&& stat -c '%a %n' private private/secret.txt output/secret.txt",
        session_id=session_id,
    )
    output = plain(result["output"])
    print(f"Create private files: output={output!r} return_code={result['return_code']} "
          f"files={list(result['files'])}")
    assert result["return_code"] == 0, f"Creating the private files failed: {output!r}"
    assert "700 private\n" in output and "600 private/secret.txt\n" in output and "600 output/secret.txt" in output, (
        f"The fixture does not have the intended modes: {output!r}"
    )
    assert result["files"].get("secret.txt") == b"hidden\n", (
        "A 0600 file in the output directory was not returned as an /execute attachment"
    )

    async with client.get(f"{api_url}/sessions/{session_id}/files/private") as response:
        assert response.status == 200, f"Expected 200 listing the private directory, got {response.status}"
        listing = await response.json()
    names = {entry["name"]: entry for entry in listing["entries"]}
    assert sorted(names) == ["secret.txt"], f"Unexpected listing of the private directory: {sorted(names)}"
    assert names["secret.txt"]["type"] == "file", f"secret.txt typed as {names['secret.txt']['type']!r}"
    print(f"GET private/ -> {sorted(names)}")

    async with client.get(f"{api_url}/sessions/{session_id}/files/private/secret.txt") as response:
        assert response.status == 200, f"GET private/secret.txt failed: {response.status}"
        content = await response.read()
    assert content == b"secret\n", f"Unexpected private/secret.txt content: {content!r}"
    print("GET private/secret.txt -> matches what executed code wrote")

    async with client.delete(f"{api_url}/sessions/{session_id}/files/private/secret.txt") as response:
        assert response.status == 204, f"DELETE private/secret.txt failed: {response.status}"
    print("DELETE private/secret.txt -> 204")

    async with client.get(f"{api_url}/sessions/{session_id}/files/private/secret.txt") as response:
        assert response.status == 404, f"Expected 404 after deleting private/secret.txt, got {response.status}"
    print("GET private/secret.txt after delete -> 404 (as expected)")


@acceptance(group="core")
async def test_ephemeral_execute(client: aiohttp.ClientSession, api_url: str, cfg: Config) -> None:
    result = await execute(client, api_url, "javascript", "console.log('from ephemeral session')")
    print(f"Ephemeral /execute: output={result['output']!r} return_code={result['return_code']}")
    assert result["return_code"] == 0, f"Ephemeral execute failed: {result}"


@acceptance(group="core")
async def test_directory_listing(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    # This test owns everything it asserts on: a plain file, a symlink to a file and a
    # symlink to a directory, all created here rather than left behind by earlier tests.
    async with client.put(f"{api_url}/sessions/{session_id}/files/hello.txt", data=b"hello world") as response:
        assert response.status == 204, f"PUT hello.txt (listing fixture) failed: {response.status}"
    fixtures = await execute(
        client, api_url, "python",
        "import os\nos.symlink('/etc/passwd', 'leak')\nos.symlink('/tmp', 'escapedir')\nprint('linked')",
        session_id=session_id,
    )
    print(f"Listing fixtures: output={fixtures['output']!r} files={list(fixtures['files'])}")

    async with client.get(f"{api_url}/sessions/{session_id}/files/") as response:
        assert response.status == 200, f"Expected 200 listing the session root, got {response.status}"
        listing = await response.json()
    names = {entry["name"]: entry for entry in listing["entries"]}
    print(f"Root listing: {sorted(names)}")

    assert listing["path"] == "", f"Expected an empty path for the root listing, got {listing['path']!r}"
    assert "hello.txt" in names, f"Root listing is missing a known file: {sorted(names)}"
    assert names["hello.txt"]["type"] == "file", f"hello.txt typed as {names['hello.txt']['type']!r}"
    assert names["hello.txt"]["size"] > 0, "hello.txt reported as empty"
    assert names["leak"]["type"] == "symlink", (
        f"A symlink must be reported as such and never followed, got {names['leak']['type']!r}"
    )

    # Unlike execution results, a listing hides nothing -- it is how a caller discovers files
    # that /execute excluded or omitted.
    await execute(client, api_url, "bash", "mkdir -p listdir/.hidden && echo x > listdir/.hidden/secret.txt && echo y > listdir/plain.txt", session_id=session_id)
    async with client.get(f"{api_url}/sessions/{session_id}/files/listdir") as response:
        assert response.status == 200, f"Expected 200 listing a subdirectory, got {response.status}"
        nested = await response.json()
    nested_names = {entry["name"]: entry for entry in nested["entries"]}
    assert nested["path"] == "listdir", f"Unexpected listing path: {nested['path']!r}"
    assert sorted(nested_names) == [".hidden", "plain.txt"], f"Unexpected listing: {sorted(nested_names)}"
    assert nested_names[".hidden"]["type"] == "directory", "A hidden directory must still be listed"
    print(f"Subdirectory listing: {sorted(nested_names)} (hidden entries included)")

    async with client.get(f"{api_url}/sessions/{session_id}/files/listdir/plain.txt") as response:
        assert response.status == 200, f"Expected 200 reading a file, got {response.status}"
        assert (await response.read()) == b"y\n", "A file GET must still return raw bytes, not a listing"
    print("GET on a file still returns bytes (as expected)")

    async with client.get(f"{api_url}/sessions/{session_id}/files/escapedir") as response:
        assert response.status == 404, (
            f"Expected 404 listing through a symlinked directory, got {response.status}"
        )
    print("GET listing on a symlinked directory -> 404 (as expected, not followed)")


@acceptance(group="core")
async def test_put_path_edges(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """PUT creates what it can and refuses what it cannot, without collateral damage."""
    files = f"{api_url}/sessions/{session_id}/files"

    async with client.put(f"{files}/deep/nested/dirs/file.txt", data=b"nested") as response:
        assert response.status == 204, f"PUT creating parent directories failed: {response.status}"
    async with client.get(f"{files}/deep/nested/dirs/file.txt") as response:
        assert response.status == 200 and (await response.read()) == b"nested", "nested PUT did not land"
    print("PUT creating missing parent directories -> 204 (as expected)")

    async with client.put(f"{files}/deep", data=b"clobber") as response:
        assert response.status == 400, f"Expected 400 writing onto a directory, got {response.status}"
    async with client.get(f"{files}/deep/nested/dirs/file.txt") as response:
        assert response.status == 200, "A refused PUT onto a directory damaged its contents"
    print("PUT onto an existing directory -> 400, directory intact (as expected)")

    async with client.put(f"{files}/plain.txt", data=b"original") as response:
        assert response.status == 204, f"PUT plain.txt failed: {response.status}"
    async with client.put(f"{files}/plain.txt/child.txt", data=b"through a file") as response:
        assert response.status == 400, (
            f"Expected 400 writing through a regular file, got {response.status}"
        )
    async with client.get(f"{files}/plain.txt") as response:
        assert (await response.read()) == b"original", "A refused PUT damaged the file in the path"
    print("PUT through a regular file -> 400, that file intact (as expected)")

    # A zero-byte file is a legitimate file, not a missing one.
    async with client.put(f"{files}/empty.txt", data=b"") as response:
        assert response.status == 204, f"Zero-byte PUT failed: {response.status}"
    async with client.get(f"{files}/empty.txt") as response:
        assert response.status == 200, f"Expected 200 reading a zero-byte file, got {response.status}"
        assert (await response.read()) == b"", "A zero-byte file read back non-empty"
    print("Zero-byte PUT -> 204, reads back empty (as expected)")


@acceptance(group="core")
async def test_put_replaces_symlink(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Writing to a name held by a symlink replaces the link, never follows it.

    Following it would write through to wherever the link points, which for a link created by
    executed code is an arbitrary path outside the session. Replacing it is both the safe
    behaviour and the one that keeps PUT's contract - the bytes end up at the sub_path asked for.
    """
    files = f"{api_url}/sessions/{session_id}/files"
    result = await execute(
        client, api_url, "python",
        "import os\nos.symlink('/etc/passwd', 'link.txt')\nprint('linked')",
        session_id=session_id,
    )
    assert result["return_code"] == 0, f"Creating the symlink failed: {result['output']!r}"

    async with client.put(f"{files}/link.txt", data=b"replaced the link") as response:
        assert response.status == 204, f"Expected 204 writing onto a symlink, got {response.status}"

    async with client.get(f"{files}/link.txt") as response:
        assert response.status == 200, f"Expected 200 reading the replacement, got {response.status}"
        assert (await response.read()) == b"replaced the link", "The replacement did not take"

    async with client.get(f"{files}/") as response:
        entries = {entry["name"]: entry for entry in (await response.json())["entries"]}
    assert entries["link.txt"]["type"] == "file", (
        f"The symlink must have been replaced by a regular file, got {entries['link.txt']['type']!r} -- "
        "a PUT that followed the link would have left the symlink in place"
    )
    print("PUT onto a symlink -> 204, link replaced by a regular file (as expected)")


@acceptance(group="core")
async def test_delete_path_edges(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """DELETE removes files and symlinks, and refuses directories and the root."""
    files = f"{api_url}/sessions/{session_id}/files"

    result = await execute(
        client, api_url, "python",
        "import os\nos.mkdir('adir')\nopen('adir/inside.txt','w').write('kept')\n"
        "os.symlink('/etc/passwd', 'alink')\nprint('set up')",
        session_id=session_id,
    )
    assert result["return_code"] == 0, f"Setting up the delete fixtures failed: {result['output']!r}"

    async with client.delete(f"{files}/adir") as response:
        assert response.status == 404, (
            f"Expected 404 deleting a directory (the files API deletes files), got {response.status}"
        )
    async with client.get(f"{files}/adir/inside.txt") as response:
        assert response.status == 200, "A refused directory DELETE removed its contents anyway"
    print("DELETE on a directory -> 404, contents intact (as expected)")

    # A symlink is removable - unlinking it is the only way to get rid of one, and it does
    # not touch whatever it points at.
    async with client.delete(f"{files}/alink") as response:
        assert response.status == 204, f"Expected 204 deleting a symlink, got {response.status}"
    async with client.get(f"{files}/") as response:
        names = [entry["name"] for entry in (await response.json())["entries"]]
    assert "alink" not in names, f"The symlink was not removed: {names}"
    print("DELETE on a symlink -> 204, link removed (as expected)")

    async with client.delete(f"{files}/") as response:
        assert response.status in (400, 404), (
            f"Expected the session root to be undeletable through the files API, got {response.status}"
        )
    async with client.get(f"{files}/adir/inside.txt") as response:
        assert response.status == 200, "Deleting the root through the files API wiped the session"
    print("DELETE on the session root -> refused, session intact (as expected)")


@acceptance(group="core")
async def test_special_file_types(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A FIFO or a socket is listed as "other", is never an attachment, and is not readable.

    Neither has bytes to serve, so the files API has to decline rather than block on a FIFO
    with no writer or fail on a socket that cannot be opened at all. Declining means the same
    404 an absent file gets - the caller asked for file content and there is none.
    """
    files = f"{api_url}/sessions/{session_id}/files"
    result = await execute(
        client, api_url, "python",
        "import os, socket\nos.mkfifo('output/a_fifo')\n"
        "s = socket.socket(socket.AF_UNIX)\ns.bind('output/a_socket')\n"
        "open('output/normal.txt','w').write('normal')\nprint('made special files')",
        session_id=session_id,
    )
    assert result["return_code"] == 0, f"Creating the special files failed: {result['output']!r}"
    assert sorted(result["files"]) == ["normal.txt"], (
        f"Only the regular file may be returned as an attachment, got {sorted(result['files'])}"
    )
    print(f"FIFO and socket excluded from attachments (got {sorted(result['files'])}, as expected)")

    async with client.get(f"{files}/output") as response:
        entries = {entry["name"]: entry for entry in (await response.json())["entries"]}
    for name in ("a_fifo", "a_socket"):
        assert entries[name]["type"] == "other", (
            f"{name} should be listed as \"other\", got {entries[name]['type']!r}"
        )
    print("FIFO and socket both listed as type \"other\" (as expected)")

    failures = []
    for name in ("a_fifo", "a_socket"):
        async with client.get(f"{files}/output/{name}") as response:
            status, body = response.status, (await response.text())[:120]
        print(f"GET the {name} -> {status} {body!r}")
        if status != 404:
            failures.append(f"GET {name}: expected 404, got {status} ({body!r})")
    assert not failures, (
        "Unreadable special files that did not return 404:\n  " + "\n  ".join(failures)
        + "\n  (a 500 means the open(2) error was not one of the errnos the handler maps to "
          "not-found: a socket gives ENXIO, where a FIFO opens fine and fails the stat check)"
    )


@acceptance(group="core")
async def test_sub_path_containment(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Odd-looking sub_paths either resolve inside the session or are refused. Never outside.

    Normalisation is lexical, so several of these are legal relative names rather than attacks:
    a directory called "...." is a perfectly good directory, a backslash is an ordinary filename
    character, and a leading "/" is stripped rather than rejected - so "//etc/passwd" addresses
    <session>/etc/passwd, not the real one. What matters is not which of 204/400 comes back but
    that the bytes never land above the session root, so each probe's exact resting place is
    pinned here.
    """
    files = f"{api_url}/sessions/{session_id}/files"
    # (URL-encoded probe, the sub_path it must resolve to, or None if it must be refused)
    probes: tuple[tuple[str, str | None], ...] = (
        ("%2e%2e/outside.txt", None),        # ..
        ("a/%2e%2e/%2e%2e/out.txt", None),   # a/../..
        ("%2e", None),                       # .
        ("%2f%2fetc/passwd", "etc/passwd"),  # a leading slash is stripped, not rejected
        ("....//x.txt", "..../x.txt"),
        ("%2e%2e%2e/y.txt", ".../y.txt"),
        ("back%5cslash.txt", "back\\slash.txt"),
        ("a//b.txt", "a/b.txt"),
        ("foo/%2e/bar.txt", "foo/bar.txt"),
    )

    failures = []
    for probe, expected in probes:
        async with client.put(URL(f"{files}/{probe}", encoded=True), data=b"probe") as response:
            status = response.status
        verdict = "refused" if expected is None else f"-> {expected!r}"
        print(f"PUT {probe!r} -> {status} ({verdict} expected)")
        if expected is None and status != 400:
            failures.append(f"{probe!r}: expected 400, got {status}")
        elif expected is not None and status != 204:
            failures.append(f"{probe!r}: expected 204 writing to {expected!r}, got {status}")
    assert not failures, "sub_path probes with the wrong status:\n  " + "\n  ".join(failures)

    # Every accepted probe must be exactly where it was supposed to land, and the session must
    # hold nothing else: a probe that escaped would be missing from here, not merely elsewhere.
    result = await execute(client, api_url, "bash", "find . -type f | sort", session_id=session_id)
    found = {line.removeprefix("./") for line in plain(result["output"]).split("\n") if line.strip()}
    expected_paths = {expected for _, expected in probes if expected is not None}
    print(f"Files in the session after the probes: {sorted(found)}")
    assert found == expected_paths, (
        f"The accepted probes did not land where they should have.\n"
        f"  expected: {sorted(expected_paths)}\n  found:    {sorted(found)}"
    )
    print(f"All {len(expected_paths)} accepted sub_paths resolved inside the session, exactly as expected")


@acceptance(group="core")
async def test_root_listing_forms(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """The session root lists as a directory, and a missing path is a 404 either way."""
    async with client.get(f"{api_url}/sessions/{session_id}/files/") as response:
        assert response.status == 200, f"Expected 200 listing the root with a trailing slash, got {response.status}"
        listing = await response.json()
    assert listing["path"] == "", f"Expected an empty path for the root listing, got {listing['path']!r}"
    print("GET /files/ -> 200 listing (as expected)")

    # Without the trailing slash the request does not name the files resource at all, so a
    # 404 is right - but it is aiohttp's, not the API's, so it has no JSON envelope.
    async with client.get(f"{api_url}/sessions/{session_id}/files") as response:
        assert response.status == 404, (
            f"Expected 404 for /files with no trailing slash, got {response.status}"
        )
    print("GET /files (no trailing slash) -> 404 (as expected)")

    async with client.get(f"{api_url}/sessions/{session_id}/files/no/such/path.txt") as response:
        assert response.status == 404, f"Expected 404 for a missing nested path, got {response.status}"
    print("GET a missing nested path -> 404 (as expected)")


@acceptance(group="core")
async def test_interrupted_put_leaves_original(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A PUT that dies mid-body leaves the previous file untouched and no debris behind.

    The body streams to a hidden temp file which is only renamed into place once it is whole,
    so an interrupted upload has nothing to commit. The temp file lands in the target file's
    parent directory, so the listing of the output directory is where a leftover would show up
    before the next execution empties it.
    """
    files = f"{api_url}/sessions/{session_id}/files"
    async with client.put(f"{files}/output/precious.txt", data=b"original bytes") as response:
        assert response.status == 204, f"PUT output/precious.txt failed: {response.status}"

    async def slow_body():
        yield b"x" * 8192
        await asyncio.sleep(30)  # cancelled long before this elapses
        yield b"never sent"

    upload = asyncio.create_task(
        client.put(f"{files}/output/precious.txt", data=slow_body()).__aenter__()
    )
    await asyncio.sleep(1.0)
    upload.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await upload
    print("Interrupted a PUT part-way through its body")

    async with client.get(f"{files}/output/precious.txt") as response:
        assert response.status == 200, f"The original file vanished: {response.status}"
        content = await response.read()
    assert content == b"original bytes", (
        f"An interrupted PUT replaced or truncated the original file: {content!r}"
    )
    print("The original file is byte-identical after the interrupted PUT (as expected)")

    async with client.get(f"{files}/output") as response:
        names = [entry["name"] for entry in (await response.json())["entries"]]
    assert not [n for n in names if n.startswith(".code_executor_upload_")], (
        f"An interrupted PUT left a staging file in the output directory: {names}"
    )
    print("No staging file left behind (as expected)")

    # The next execution starts from an empty output directory, staging file or not.
    result = await execute(client, api_url, "bash", "true", session_id=session_id)
    assert result["files"] == {}, f"The emptied output directory returned files: {sorted(result['files'])}"
    print("The next execution returns an empty output directory (as expected)")
