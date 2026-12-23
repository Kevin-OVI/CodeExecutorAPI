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
        f"for i in $(seq 1 {total}); do printf 'content %s' \"$i\" > \"output/out_$i.txt\"; done",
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
    assert len(set(result["files"]) | set(omitted)) == total, "Some output files were reported nowhere"

    # An omitted file is not a lost file: it must still be retrievable individually.
    probe = omitted[0]
    async with client.get(f"{api_url}/sessions/{session_id}/files/output/{probe}") as response:
        assert response.status == 200, f"Expected 200 fetching omitted file {probe}, got {response.status}"
        assert (await response.read()).startswith(b"content "), f"Unexpected content for {probe}"
    print(f"Omitted file {probe} still retrievable via the files API (as expected)")

    # A session over the attachment cap must stay usable, not become permanently broken.
    result = await execute(client, api_url, "bash", "echo still-alive", session_id=session_id)
    assert result["return_code"] == 0, f"Follow-up execute on a large session failed: {result}"
    assert result["files"] == {} and result["omitted_files"] == [], (
        f"A no-op run over a previously full output directory must return nothing: {sorted(result['files'])}"
    )
    print("Follow-up execute on the same over-cap session -> ok, output directory emptied")


@acceptance(group="results")
async def test_output_directory_semantics(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Only regular files directly in the output directory come back as attachments.

    The API creates and empties `output` before every execution, so the code writes into it
    with no `mkdir`. Everything else - files elsewhere in the session, subdirectories of
    `output` (and their contents), hidden $HOME noise - stays reachable through the files API
    and out of the response.
    """
    result = await execute(
        client, api_url, "bash",
        "echo real > output/result.txt && echo secret > output/.env"
        " && mkdir -p output/subdir .cache/pip && echo deep > output/subdir/deep.txt"
        " && echo junk > .cache/pip/blob && echo noise > noise.txt",
        session_id=session_id,
    )
    assert result["return_code"] == 0, f"Creating the files failed: {result['output']!r}"
    assert sorted(result["files"]) == [".env", "result.txt"], (
        f"Only the output directory's direct regular files may be attached: {sorted(result['files'])}"
    )
    assert result["files"]["result.txt"] == b"real\n", "Attachment carried the wrong bytes"
    print(f"Output-directory files attached, everything else excluded (got {sorted(result['files'])})")

    # The excluded entries stay visible and readable through the files API.
    for sub_path, expected in (
        ("output/subdir/deep.txt", b"deep\n"),
        (".cache/pip/blob", b"junk\n"),
        ("noise.txt", b"noise\n"),
    ):
        async with client.get(f"{api_url}/sessions/{session_id}/files/{sub_path}") as response:
            assert response.status == 200, f"GET {sub_path} failed: {response.status}"
            assert await response.read() == expected, f"Wrong bytes for {sub_path}"
    print("Excluded files are still reachable through the files API (as expected)")


@acceptance(group="results")
async def test_output_files_cleared_between_runs(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """The output directory is emptied before every execution.

    A run's response describes that run alone: a file an earlier run wrote, or one a `PUT`
    put into `output` beforehand, is not returned again. The clearing is confined to `output`,
    so the rest of the session keeps what the execution before it left there.
    """
    async with client.put(f"{api_url}/sessions/{session_id}/files/output/seeded.txt", data=b"seeded") as response:
        assert response.status == 204, f"PUT output/seeded.txt failed: {response.status}"
    async with client.put(f"{api_url}/sessions/{session_id}/files/input.txt", data=b"input") as response:
        assert response.status == 204, f"PUT input.txt failed: {response.status}"

    result = await execute(client, api_url, "bash", "echo written > output/written.txt", session_id=session_id)
    assert result["return_code"] == 0, f"Writing an output file failed: {result['output']!r}"
    assert "deleted_files" not in result, "deleted_files must be gone from the response JSON"
    assert result["files"] == {"written.txt": b"written\n"}, (
        f"The response must hold this run's files alone: {sorted(result['files'])}"
    )
    print(f"A file seeded before the run was dropped, the run's own file returned (got {sorted(result['files'])})")

    for attempt in (1, 2):
        result = await execute(client, api_url, "bash", "true", session_id=session_id)
        assert result["return_code"] == 0, f"No-op run {attempt} failed: {result['output']!r}"
        assert "deleted_files" not in result, "deleted_files must be gone from the response JSON"
        assert result["files"] == {} and result["omitted_files"] == [], (
            f"No-op run {attempt} re-sent what the previous run left: {sorted(result['files'])}"
        )
    print("No-op runs return an empty output directory (as expected)")

    for sub_path in ("output/seeded.txt", "output/written.txt"):
        async with client.get(f"{api_url}/sessions/{session_id}/files/{sub_path}") as response:
            assert response.status == 404, (
                f"{sub_path} survived the clearing of the output directory: {response.status}"
            )
    print("The cleared files are gone from the session too (as expected)")

    async with client.get(f"{api_url}/sessions/{session_id}/files/input.txt") as response:
        assert response.status == 200, f"The clearing must not reach outside output/: {response.status}"
        assert await response.read() == b"input", "A file outside the output directory was altered"
    print("A file outside the output directory is untouched (as expected)")


@acceptance(group="results")
async def test_output_file_deletion(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A file the code removes is simply absent from the response."""
    result = await execute(
        client, api_url, "bash",
        "echo here > output/gone.txt && rm output/gone.txt && echo kept > output/kept.txt",
        session_id=session_id,
    )
    assert result["return_code"] == 0, f"Writing and removing output files failed: {result['output']!r}"
    assert "deleted_files" not in result, "deleted_files must be gone from the response JSON"
    assert result["files"] == {"kept.txt": b"kept\n"} and result["omitted_files"] == [], (
        f"A file the run removed must not be reported: {sorted(result['files'])}"
    )
    print("A removed output file is absent from the response (as expected)")


# Names executed code can legally create that a Content-Disposition header cannot carry in a
# plain `filename` parameter. Quotes and newlines would terminate or inject header syntax; the
# rest are simply non-ASCII or reserved. All of them have to survive in the RFC 5987
# `filename*` parameter instead - or, for the plain-token names, in a plain `filename`.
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
)


# A newline cannot be carried in a URL path, so that one name is exercised as an attachment
# only - which is the half that matters, since it is the header it must not be able to break.
_RETRIEVABLE_AWKWARD_NAMES = tuple(name for name in _AWKWARD_NAMES if "\n" not in name)


@acceptance(group="results")
async def test_awkward_result_filenames(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A result attachment's file name survives the response header exactly.

    This is what `_content_disposition` in file_helpers.py exists for, and nothing has tested
    it beyond plain ASCII. `part.filename` resolves the RFC 5987 `filename*` parameter when
    one is present and the plain `filename` otherwise, so every name must come back
    byte-identical either way.
    """
    # Written with Python rather than the shell so the names need no quoting gymnastics.
    literals = ", ".join(repr(name) for name in _AWKWARD_NAMES)
    code = (
        "import pathlib\n"
        f"names = [{literals}]\n"
        "for name in names:\n"
        "    (pathlib.Path('output') / name).write_text('content of ' + name)\n"
        "print('wrote', len(names))"
    )
    result = await execute(client, api_url, "python", code, session_id=session_id)
    assert result["return_code"] == 0, f"Creating the awkward-named files failed: {result['output']!r}"

    returned = set(result["files"])
    print(f"Awkward names returned as attachments: {sorted(returned)}")
    missing = [name for name in _AWKWARD_NAMES if name not in returned]
    assert not missing, (
        f"These names did not round-trip through Content-Disposition: {missing} -- got {sorted(returned)}"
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
        url = URL(f"{api_url}/sessions/{session_id}/files/output/{quote(name, safe='/')}", encoded=True)
        async with client.get(url) as response:
            assert response.status == 200, f"GET {name!r} failed: {response.status}"
            assert (await response.read()) == f"content of {name}".encode(), f"Wrong bytes for {name!r}"
    print("All awkward names are individually retrievable through the files API (as expected)")


@acceptance(group="results")
async def test_non_utf8_filename_omitted(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A filename that is not valid UTF-8 is named in omitted_files, never a 500.

    The name cannot go in a `filename*` parameter (percent-encoding it requires encoding it as
    UTF-8 first), so the attachment is dropped - but the run succeeded, so the response must
    still describe the output directory. The listing is where such a file stays discoverable.
    """
    result = await execute(
        client, api_url, "bash",
        r"printf 'x' > $'output/bad\xff\xfe.txt' && echo readable > output/fine.txt && echo done",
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
    print("Non-UTF-8 filename -> omitted_files (as expected), siblings unaffected")

    # Unlike execution results, the listing hides nothing - it is the only way to see it.
    async with client.get(f"{api_url}/sessions/{session_id}/files/output") as response:
        assert response.status == 200, f"Expected 200 listing the output directory, got {response.status}"
        names = [entry["name"] for entry in (await response.json())["entries"]]
    assert bad_name in names, f"The listing must still show a non-UTF-8 name, got {names!r}"
    print("The directory listing still shows the non-UTF-8 name (as expected)")


@acceptance(group="results")
async def test_non_regular_output_entries_excluded(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A symlink or FIFO directly in the output directory is never opened as a result.

    The listing reports them by type and the collector filters on it, so no descriptor is
    ever taken on anything but a regular file - which is also what keeps a symlink from
    being followed out of the session tree.
    """
    result = await execute(
        client, api_url, "bash",
        "mkfifo output/pipe && ln -s /etc/passwd output/leak && echo done",
        session_id=session_id,
    )
    assert result["return_code"] == 0, f"Creating a FIFO and a symlink failed: {result['output']!r}"
    assert result["files"] == {} and result["omitted_files"] == [], (
        f"Non-regular entries must stay out of the results: {result['files']} / {result['omitted_files']}"
    )
    print("FIFO and symlink excluded from attachments (as expected)")

    async with client.get(f"{api_url}/sessions/{session_id}/files/output") as response:
        assert response.status == 200, f"Expected 200 listing the output directory, got {response.status}"
        entries = {entry["name"]: entry["type"] for entry in (await response.json())["entries"]}
    assert entries.get("pipe") == "other", f"A FIFO must be listed, got {entries!r}"
    assert entries.get("leak") == "symlink", f"A symlink must be listed, got {entries!r}"
    print("Non-regular entries are still visible in the listing, with their types (as expected)")


@acceptance(group="results")
async def test_output_directory_removed_or_replaced(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Code that removes or replaces the output directory gets a clean empty result.

    The directory is ensured before the container starts, so what the code itself does to
    it is only seen at collection time: a missing output directory, or one replaced by a
    symlink, means no attachments, never a failed response. The next execution's ensure step
    then refuses to replace a non-directory with a 500, which a caller can undo through the
    files API.
    """
    result = await execute(client, api_url, "bash", "echo kept > output/kept.txt", session_id=session_id)
    assert result["return_code"] == 0, f"Writing output/kept.txt failed: {result['output']!r}"
    assert result["files"].get("kept.txt") == b"kept\n", f"kept.txt was not returned: {sorted(result['files'])}"

    result = await execute(client, api_url, "bash", "rm -rf output && echo gone", session_id=session_id)
    assert result["return_code"] == 0, f"Removing the output directory failed: {result['output']!r}"
    assert result["files"] == {} and result["omitted_files"] == [], (
        f"A removed output directory must mean no attachments: {result['files']}"
    )
    print("Removed output directory -> successful run, no attachments (as expected)")

    result = await execute(client, api_url, "bash", "rm -rf output && ln -s /etc output && echo linked", session_id=session_id)
    assert result["return_code"] == 0, f"Symlinking over the output directory failed: {result['output']!r}"
    assert result["files"] == {} and result["omitted_files"] == [], (
        f"A symlinked output directory must mean no attachments: {result['files']}"
    )
    print("Symlinked output directory -> successful run, no attachments (as expected)")

    # The symlink now sits where the output directory belongs, so the next execution cannot
    # be set up: a 500, and the caller can remove the symlink through the files API.
    result = await execute(
        client, api_url, "bash", "echo anything", session_id=session_id, expected_status=500,
    )
    print(f"Execution against a symlinked output directory -> 500 (as expected)")
    async with client.delete(f"{api_url}/sessions/{session_id}/files/output") as response:
        assert response.status == 204, f"Deleting the output symlink failed: {response.status}"

    result = await execute(client, api_url, "bash", "echo recovered > output/back.txt", session_id=session_id)
    assert result["return_code"] == 0, f"Recovering after the cleanup failed: {result['output']!r}"
    assert result["files"].get("back.txt") == b"recovered\n", (
        f"The output directory must work again after the symlink was removed: {sorted(result['files'])}"
    )
    print("Output directory recreated after the symlink was deleted (as expected)")


@acceptance(group="results")
async def test_output_files_mode_none(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """`output_files_mode=none` returns a result with no file information at all.

    The files still exist in the session - the mode only selects what the response carries -
    so the files API still lists and serves them afterwards.
    """
    result = await execute(
        client, api_url, "bash",
        "echo one > output/one.txt && echo two > output/two.txt",
        session_id=session_id, output_files_mode="none",
    )
    print(f"output_files_mode=none run: return_code={result['return_code']} json keys={sorted(result)}")
    assert result["return_code"] == 0, f"Writing the files failed: {result['output']!r}"
    assert result["files"] == {}, f"'none' must send no file parts: {result['files']}"
    assert "omitted_files" not in result, f"'none' must leave omitted_files out: {result!r}"
    assert "output_files" not in result, f"'none' must leave output_files out: {result!r}"
    print("'none' -> no file parts, no file keys in the JSON (as expected)")

    async with client.get(f"{api_url}/sessions/{session_id}/files/output") as response:
        assert response.status == 200, f"Expected 200 listing the output directory, got {response.status}"
        names = {entry["name"] for entry in (await response.json())["entries"]}
    assert {"one.txt", "two.txt"} <= names, f"The files must still exist, listing shows: {names!r}"
    async with client.get(f"{api_url}/sessions/{session_id}/files/output/one.txt") as response:
        assert response.status == 200, f"Expected 200 fetching one.txt, got {response.status}"
        assert (await response.read()) == b"one\n", "one.txt lost or corrupted its content"
    print("The files are still listed and readable through the files API (as expected)")


@acceptance(group="results", timeout=300.0)
async def test_output_files_mode_filenames(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """`output_files_mode=filenames` names every output file in the JSON result, with no file parts.

    The names are uncapped by MAX_RESULT_ATTACHMENTS - the cap bounds the bytes the content
    costs, and the list is what the collector already produced - and the files stay unopened,
    so even a name that is not valid UTF-8 is listed (the listing decodes it with
    surrogateescape and JSON round-trips it, as omitted_files already proves).
    """
    result = await execute(
        client, api_url, "bash",
        r"echo a > output/a.txt && echo b > output/b.txt && printf 'x' > $'output/bad_\xff\xfe.txt'",
        session_id=session_id, output_files_mode="filenames",
    )
    print(f"output_files_mode=filenames run: return_code={result['return_code']} output_files={result.get('output_files')!r}")
    assert result["return_code"] == 0, f"Writing the files failed: {result['output']!r}"
    assert result["files"] == {}, f"'filenames' must send no file parts: {result['files']}"
    assert "omitted_files" not in result, f"'filenames' must leave omitted_files out: {result!r}"
    assert result["output_files"] == ["a.txt", "b.txt", "bad_\udcff\udcfe.txt"], (
        f"'filenames' must list every output file sorted, got {result.get('output_files')!r}"
    )
    print("'filenames' -> every name in the JSON, non-UTF-8 included, no content (as expected)")

    # Past MAX_RESULT_ATTACHMENTS the names still all come back: only the content is capped.
    total = cfg.max_result_attachments + 50
    result = await execute(
        client, api_url, "bash",
        f"rm -rf output/* && for i in $(seq 1 {total}); do printf 'content %s' \"$i\" > \"output/out_$i.txt\"; done",
        session_id=session_id, output_files_mode="filenames",
    )
    assert result["return_code"] == 0, f"Creating {total} files failed: {result['output']!r}"
    assert result["files"] == {}, f"'filenames' must send no file parts even past the cap: {result['files']}"
    assert result["output_files"] == sorted(f"out_{i}.txt" for i in range(1, total + 1)), (
        f"The name list must be uncapped: expected {total} names, got {len(result['output_files'])}"
    )
    print(f"{total} files -> {len(result['output_files'])} names, zero attachments (as expected)")
