from urllib.parse import quote
import aiohttp
from yarl import URL
from tests.client import execute
from tests.conftest import Config, acceptance


@acceptance(group="results", timeout=300.0)
async def test_result_attachment_cap(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    total = cfg.max_result_attachments + 50
    result = await execute(
        client, api_url, "bash",
        f"for i in $(seq 1 {total}); do printf 'content %s' \"$i\" > \"out_$i.txt\"; done",
        session_id=session_id,
    )
    omitted = result["omitted_files"]
    print(f"Created {total} files -> {len(result['files'])} attachments, {len(omitted)} omitted")

    assert result["return_code"] == 0, f"Creating {total} files failed: {result['output']!r}"
    assert len(result["files"]) == cfg.max_result_attachments, (
        f"Expected exactly {cfg.max_result_attachments} attachments, got {len(result['files'])} -- "
        "the server's MAX_RESULT_ATTACHMENTS probably differs from --max-result-attachments"
    )
    assert len(omitted) == total - cfg.max_result_attachments, (
        f"Expected {total - cfg.max_result_attachments} omitted files, got {len(omitted)}"
    )
    assert not (set(result["files"]) & set(omitted)), "A file was both attached and omitted"
    assert len(set(result["files"]) | set(omitted)) == total, "Some changed files were reported nowhere"

    # An omitted file is not a lost file: it must still be retrievable individually.
    probe = omitted[0]
    async with client.get(f"{api_url}/sessions/{session_id}/files/{probe}") as response:
        assert response.status == 200, f"Expected 200 fetching omitted file {probe}, got {response.status}"
        assert (await response.read()).startswith(b"content "), f"Unexpected content for {probe}"
    print(f"Omitted file {probe} still retrievable via the files API (as expected)")

    # A session over the attachment cap must stay usable, not become permanently broken.
    result = await execute(client, api_url, "bash", "echo still-alive", session_id=session_id)
    assert result["return_code"] == 0, f"Follow-up execute on a large session failed: {result}"
    assert not result["files"] and not result["omitted_files"], (
        f"A no-op run reported changes: {sorted(result['files'])} / {result['omitted_files']}"
    )
    print("Follow-up execute on the same over-cap session -> ok, nothing reported as changed")


@acceptance(group="results")
async def test_change_detection_stability(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    async with client.put(f"{api_url}/sessions/{session_id}/files/uploaded.txt", data=b"uploaded") as response:
        assert response.status == 204, f"PUT failed: {response.status}"

    result = await execute(
        client, api_url, "bash",
        "mkdir -p made/deeper && echo created > made/deeper/by_container.txt",
        session_id=session_id,
    )
    assert "made/deeper/by_container.txt" in result["files"], (
        f"A container-created file was not returned: {sorted(result['files'])}"
    )
    assert "uploaded.txt" not in result["files"], "An untouched upload was reported as changed"

    # Both the API-created and the container-created file must now be treated as unchanged.
    # Before identity mapping the container-created one was re-sent on every single run.
    for attempt in (1, 2):
        result = await execute(client, api_url, "bash", "true", session_id=session_id)
        assert not result["files"], (
            f"No-op run {attempt} re-reported unchanged files: {sorted(result['files'])}"
        )
        assert not result["deleted_files"], f"No-op run {attempt} reported deletions: {result['deleted_files']}"
    print("Repeated no-op runs report no changes for API- and container-created files (as expected)")

    # Rewriting with different content must still be caught, in both locations.
    result = await execute(
        client, api_url, "bash",
        "echo rewritten > made/deeper/by_container.txt && echo rewritten > uploaded.txt",
        session_id=session_id,
    )
    assert set(result["files"]) == {"made/deeper/by_container.txt", "uploaded.txt"}, (
        f"Rewrites were not detected: {sorted(result['files'])}"
    )
    print("Rewrites detected for both file origins (as expected)")

    result = await execute(client, api_url, "bash", "rm uploaded.txt", session_id=session_id)
    assert result["deleted_files"] == ["uploaded.txt"], f"Deletion not detected: {result['deleted_files']}"
    print("Deletion still detected (as expected)")


@acceptance(group="results")
async def test_home_directory_noise_excluded(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    # The session directory is the container's $HOME, so tool caches land in it. They must not
    # drown the real results, but must remain visible through the files API.
    result = await execute(
        client, api_url, "bash",
        "mkdir -p .cache/pip .local/lib && echo junk > .cache/pip/blob && echo junk > .local/lib/mod.py && echo real > result.txt",
        session_id=session_id,
    )
    assert sorted(result["files"]) == ["result.txt"], (
        f"Hidden directories leaked into the attachments: {sorted(result['files'])}"
    )
    print(f"Hidden $HOME directories excluded from attachments (got {sorted(result['files'])})")

    async with client.get(f"{api_url}/sessions/{session_id}/files/.cache/pip") as response:
        assert response.status == 200, f"Excluded files must stay listable, got {response.status}"
        names = [entry["name"] for entry in (await response.json())["entries"]]
    assert names == ["blob"], f"Unexpected listing of an excluded directory: {names}"
    print("Excluded directories are still reachable through the files API (as expected)")


# Names executed code can legally create that a Content-Disposition header cannot carry in a
# plain `filename` parameter. Quotes and newlines would terminate or inject header syntax; the
# slash would be stripped by a conforming client (RFC 6266); the rest are simply non-ASCII or
# reserved. All of them have to survive in the RFC 5987 `filename*` parameter instead.
_AWKWARD_NAMES: tuple[str, ...] = (
    "sp ace.txt",
    "café.txt",
    "日本語.txt",
    'we"ird.txt',
    "per%cent.txt",
    "semi;colon.txt",
    "quo'te.txt",
    "e=quals.txt",
    "new\nline.txt",
    "nested/dir/deep.txt",
)


# A newline cannot be carried in a URL path, so that one name is exercised as an attachment
# only - which is the half that matters, since it is the header it must not be able to break.
_RETRIEVABLE_AWKWARD_NAMES = tuple(name for name in _AWKWARD_NAMES if "\n" not in name)


@acceptance(group="results")
async def test_awkward_result_filenames(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A result attachment's sub_path survives the response header exactly.

    This is what `_content_disposition` in file_helpers.py exists for, and nothing has tested
    it beyond plain ASCII. `part.filename` prefers the RFC 5987 `filename*` parameter, so it
    must come back byte-identical; the flattened ASCII `filename` fallback must simultaneously
    be free of anything that could alter the header.
    """
    # Written with Python rather than the shell so the names need no quoting gymnastics.
    literals = ", ".join(repr(name) for name in _AWKWARD_NAMES)
    code = (
        "import pathlib\n"
        f"names = [{literals}]\n"
        "for name in names:\n"
        "    p = pathlib.Path(name)\n"
        "    p.parent.mkdir(parents=True, exist_ok=True)\n"
        "    p.write_text('content of ' + name)\n"
        "print('wrote', len(names))"
    )
    result = await execute(client, api_url, "python", code, session_id=session_id)
    assert result["return_code"] == 0, f"Creating the awkward-named files failed: {result['output']!r}"

    returned = set(result["files"])
    print(f"Awkward names returned as attachments: {sorted(returned)}")
    missing = [name for name in _AWKWARD_NAMES if name not in returned]
    assert not missing, (
        f"These names did not round-trip through Content-Disposition: {missing} -- "
        f"got {sorted(returned)}"
    )

    for name in _AWKWARD_NAMES:
        expected = f"content of {name}".encode()
        assert result["files"][name] == expected, (
            f"Attachment {name!r} carried the wrong bytes: {result['files'][name]!r}"
        )
    print("All awkward names round-tripped exactly, with matching content (as expected)")

    # And each one is still addressable individually through the files API. The sub_path has
    # to be percent-encoded into the URL - leaving a literal '%' in would make yarl read
    # "per%cent.txt" as an escape sequence - so the request is built pre-encoded.
    for name in _RETRIEVABLE_AWKWARD_NAMES:
        url = URL(f"{api_url}/sessions/{session_id}/files/{quote(name, safe='/')}", encoded=True)
        async with client.get(url) as response:
            assert response.status == 200, f"GET {name!r} failed: {response.status}"
            assert (await response.read()) == f"content of {name}".encode(), f"Wrong bytes for {name!r}"
    print("All awkward names are individually retrievable through the files API (as expected)")


@acceptance(group="results")
async def test_non_utf8_filename_omitted(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A filename that is not valid UTF-8 is named in omitted_files, never a 500.

    The name cannot go in a `filename*` parameter (percent-encoding it requires encoding it as
    UTF-8 first), so the attachment is dropped - but the run succeeded, so the response must
    still describe what changed. The listing is where such a file stays discoverable.
    """
    result = await execute(
        client, api_url, "bash",
        r"printf 'x' > $'bad\xff\xfe.txt' && echo readable > fine.txt && echo done",
        session_id=session_id,
    )
    print(f"Non-UTF-8 filename run: return_code={result['return_code']} "
          f"files={sorted(result['files'])} omitted={result['omitted_files']!r}")

    assert result["return_code"] == 0, f"Creating a non-UTF-8 filename failed: {result['output']!r}"
    # surrogateescape is how the server decoded the raw bytes, and json round-trips it exactly.
    bad_name = "bad\udcff\udcfe.txt"
    assert bad_name in result["omitted_files"], (
        f"A non-UTF-8 filename must be named in omitted_files, got {result['omitted_files']!r}"
    )
    assert bad_name not in result["files"], "A non-UTF-8 filename must not be sent as an attachment"
    assert result["files"].get("fine.txt") == b"readable\n", (
        f"An unreadable sibling must not disturb the other attachments: {sorted(result['files'])}"
    )
    print(f"Non-UTF-8 filename -> omitted_files (as expected), siblings unaffected")

    # Unlike execution results, the listing hides nothing - it is the only way to see it.
    async with client.get(f"{api_url}/sessions/{session_id}/files/") as response:
        assert response.status == 200, f"Expected 200 listing the session root, got {response.status}"
        names = [entry["name"] for entry in (await response.json())["entries"]]
    assert bad_name in names, f"The listing must still show a non-UTF-8 name, got {names!r}"
    print("The directory listing still shows the non-UTF-8 name (as expected)")


@acceptance(group="results", timeout=300.0)
async def test_deleted_files_not_truncated(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """deleted_files is never capped, unlike the attachment list.

    MAX_RESULT_ATTACHMENTS bounds what the response *carries*; a deletion carries nothing, so
    there is no reason to truncate it and the README says it is not.
    """
    total = cfg.max_result_attachments + 50
    result = await execute(
        client, api_url, "bash", f"for i in $(seq 1 {total}); do echo x > \"gone_$i.txt\"; done",
        session_id=session_id,
    )
    assert result["return_code"] == 0, f"Creating {total} files failed: {result['output']!r}"

    result = await execute(client, api_url, "bash", "rm gone_*.txt", session_id=session_id)
    print(f"Deleted {total} files -> {len(result['deleted_files'])} named in deleted_files")
    assert result["return_code"] == 0, f"Deleting the files failed: {result['output']!r}"
    assert len(result["deleted_files"]) == total, (
        f"deleted_files was truncated: expected {total} names, got {len(result['deleted_files'])}"
    )
    assert set(result["deleted_files"]) == {f"gone_{i}.txt" for i in range(1, total + 1)}, (
        "deleted_files did not name exactly the files that were removed"
    )
    print(f"All {total} deletions reported, past the {cfg.max_result_attachments} attachment cap (as expected)")


@acceptance(group="results")
async def test_change_detection_adversarial(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Changes that a naive (size, mtime) stamp would miss are still reported.

    Change detection compares (inode, size, mtime, ctime) rather than hashing, which is what
    makes these three cases interesting: each defeats one component and has to be caught by
    another. ctime is the backstop, and it cannot be forged without privileges the container
    does not have.
    """
    async with client.put(f"{api_url}/sessions/{session_id}/files/probe.txt", data=b"AAAA") as response:
        assert response.status == 204, f"PUT probe.txt failed: {response.status}"

    # Same size, and mtime deliberately restored afterwards: only ctime moved.
    result = await execute(
        client, api_url, "python",
        "import os\nst = os.stat('probe.txt')\n"
        "open('probe.txt', 'w').write('BBBB')\n"
        "os.utime('probe.txt', ns=(st.st_atime_ns, st.st_mtime_ns))\n"
        "print('rewritten with mtime restored')",
        session_id=session_id,
    )
    print(f"Same-size rewrite with mtime restored -> files={sorted(result['files'])}")
    assert result["files"].get("probe.txt") == b"BBBB", (
        "A same-size rewrite with a restored mtime was not detected -- the ctime component of "
        f"the change signature is not doing its job: {sorted(result['files'])}"
    )

    # Delete and recreate with identical content, size and mtime: only the inode moved.
    result = await execute(
        client, api_url, "python",
        "import os\nst = os.stat('probe.txt')\nos.remove('probe.txt')\n"
        "open('probe.txt', 'w').write('BBBB')\n"
        "os.utime('probe.txt', ns=(st.st_atime_ns, st.st_mtime_ns))\n"
        "print('recreated identically')",
        session_id=session_id,
    )
    print(f"Delete-and-recreate with identical content/size/mtime -> files={sorted(result['files'])} "
          f"deleted={result['deleted_files']}")
    assert "probe.txt" in result["files"], (
        "A delete-and-recreate with identical metadata was not detected -- the inode component "
        f"of the change signature is not doing its job: {sorted(result['files'])}"
    )
    assert not result["deleted_files"], (
        f"A file that exists again at collect time must not be reported deleted: {result['deleted_files']}"
    )

    # A rename is one deletion plus one creation, carrying the original bytes.
    result = await execute(client, api_url, "bash", "mv probe.txt renamed.txt", session_id=session_id)
    print(f"Rename -> files={sorted(result['files'])} deleted={result['deleted_files']}")
    assert result["deleted_files"] == ["probe.txt"], f"Rename source not reported deleted: {result['deleted_files']}"
    assert result["files"].get("renamed.txt") == b"BBBB", (
        f"Rename destination not returned with the original bytes: {sorted(result['files'])}"
    )
    print("All three adversarial change cases detected (as expected)")


@acceptance(group="results")
async def test_hidden_file_vs_hidden_directory(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Only hidden *directories* are excluded from results; a hidden file is a real result.

    The exclusion exists because the session directory doubles as $HOME and package managers
    fill it with dot-directories. A single dotfile that executed code wrote deliberately is
    not that, so it must come back.
    """
    result = await execute(
        client, api_url, "bash",
        "echo secret > .env && mkdir -p .cache && echo noise > .cache/blob && echo plain > visible.txt",
        session_id=session_id,
    )
    print(f"Hidden file vs hidden directory -> files={sorted(result['files'])}")
    assert result["files"].get(".env") == b"secret\n", (
        f"A hidden file at the session root must be returned as a result: {sorted(result['files'])}"
    )
    assert not any(name.startswith(".cache/") for name in result["files"]), (
        f"A hidden directory's contents must stay out of the results: {sorted(result['files'])}"
    )
    assert result["files"].get("visible.txt") == b"plain\n", f"Missing the plain file: {sorted(result['files'])}"
    print("Hidden file returned, hidden directory excluded (as expected)")
