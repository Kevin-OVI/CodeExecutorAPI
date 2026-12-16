import contextlib
import errno
import logging

from aiohttp import MultipartWriter, web
from aiohttp.http_exceptions import BadHttpMessage

from ..config import MAX_CODE_LENGTH, MAX_RESULT_ATTACHMENTS, OUTPUT_DIRECTORY
from ..executor import run_code_async
from ..file_helpers import read_content
from ..sessions import (
    ExecutionLimitReached,
    QuotaSetupFailed,
    SessionLimitReached,
    SessionLockTimeout,
    SessionManager,
    SessionNotFound,
    SessionResourceLimitReached,
)
from ..validation import (
    FileOutputMode,
    ValidationError,
    parse_internet_access,
    parse_output_files_mode,
    validate_code,
    validate_language,
)

__all__ = ("handle_execute",)
LOGGER = logging.getLogger(__name__)


async def _read_text_part(part, max_size: int) -> str:
    content = await read_content(part, max_size)
    try:
        return content.decode(part.get_charset(default="utf-8"))
    except (LookupError, UnicodeDecodeError) as exc:
        raise ValidationError("Multipart text fields must use a valid character encoding") from exc


async def handle_execute(request: web.Request) -> web.Response:
    session_manager: SessionManager = request.app["session_manager"]
    session_id: str | None = request.match_info.get("session_id")
    ephemeral = session_id is None

    # Checked before anything else, including creating the ephemeral session: request.multipart()
    # fails inside aiohttp's own parser on a body that is not multipart, so there is no point
    # standing a session up only to tear it down again for a request already known to be bad.
    if request.content_type != "multipart/form-data":
        return web.json_response({"error": "Request must be multipart/form-data"}, status=400)

    try:
        # An ephemeral session is held locked from creation, so a concurrent create() cannot
        # evict it before it runs. It is deleted in the `finally` below either way.
        async with (session_manager.create_locked() if ephemeral else session_manager.locked(session_id)) as session:
            session_id = session.id
            language: str | None = None
            code: str | None = None
            internet_access: str | None = None
            output_files_mode: str | None = None
            staged: list[tuple[str, str]] = []

            try:
                try:
                    reader = await request.multipart()
                    async for part in reader:
                        if part.name == "language":
                            try:
                                language = (await _read_text_part(part, 64)).strip()
                            except web.HTTPRequestEntityTooLarge:
                                # The cap itself is right - the field should not be unbounded -
                                # but a string that long names no supported language, which is
                                # invalid input, not a request-size problem.
                                raise ValidationError("Language is unsupported") from None
                        elif part.name == "code":
                            code = await _read_text_part(part, MAX_CODE_LENGTH)
                        elif part.name == "internet_access":
                            try:
                                internet_access = (await _read_text_part(part, 64)).strip()
                            except web.HTTPRequestEntityTooLarge:
                                # As with `language`: the longest valid value is "false", so an
                                # over-long one is an invalid value, not a request-size problem.
                                raise ValidationError("'internet_access' must be 'true' or 'false'") from None
                        elif part.name == "output_files_mode":
                            try:
                                output_files_mode = (await _read_text_part(part, 64)).strip()
                            except web.HTTPRequestEntityTooLarge:
                                # As with `internet_access`: the longest valid value is
                                # "filenames", so an over-long one is an invalid value, not a
                                # request-size problem.
                                raise ValidationError(
                                    "'output_files_mode' must be 'none', 'filenames' or 'full'"
                                ) from None
                        elif part.name == "attachments":
                            if part.filename is None:
                                return web.json_response({"error": "attachments parts must be files"}, status=400)
                            staged.append(await session.stage_file(part.filename, part))
                        else:
                            return web.json_response({"error": f"Unsupported multipart field: {part.name}"}, status=400)
                except (AssertionError, ValueError, BadHttpMessage) as exc:
                    # A body that claims multipart but is malformed some other way fails inside
                    # the parser rather than in any validation of ours: a missing boundary
                    # parameter raises ValueError, and a part header aiohttp cannot parse - a NUL
                    # in an attachment filename, say - raises BadHttpMessage, which carries a 400
                    # code but is not an HTTPException, so nothing converts it on its own.
                    #
                    # Nothing else raised above derives from any of these: the API's own errors
                    # are plain Exceptions or HTTPExceptions, and the one ValueError subclass in
                    # reach, UnicodeDecodeError, is already converted by _read_text_part.
                    raise ValidationError("Request body is not valid multipart/form-data") from exc

                validate_language(language)
                validate_code(code)
                allow_network = parse_internet_access(internet_access)
                file_output_mode = parse_output_files_mode(output_files_mode)
                assert language is not None and code is not None

                # Each entry leaves the list before its commit, which deals with the staged file
                # itself whatever happens - including a cancellation, which it sees through
                # rather than let the `finally` below race a commit still running in the
                # helper. So the `finally` discards exactly those attachments whose commit was
                # never attempted. This is not atomic - os.replace has overwritten the previous
                # content by the time a later one fails.
                while staged:
                    normalised_sub_path, temporary_name = staged.pop(0)
                    await session.commit_staged_file(normalised_sub_path, temporary_name)
            finally:
                for normalised_sub_path, temporary_name in staged:
                    with contextlib.suppress(OSError):
                        await session.discard_staged_file(normalised_sub_path, temporary_name)

            async with session_manager.execution_slot():
                result = await run_code_async(session, language, code, internet_access=allow_network)

                result_json = {
                    "output": result.execution_result.output,
                    "return_code": result.execution_result.return_code,
                    "execution_time": result.execution_result.execution_time,
                    "timed_out": result.execution_result.timed_out,
                }
                payloads = []
                if file_output_mode is FileOutputMode.FULL:
                    # Split the run's output files into what this response carries and what it
                    # only names. Everything is opened up front because the JSON part comes first
                    # and has to already know the final omitted list, so a file that turns out to
                    # be unreadable has to be discovered before that part is written.
                    #
                    # `output_files` is sorted, so the cut is deterministic and `omitted_files`
                    # comes out sorted too. An unreadable file does not consume an attachment
                    # slot, so a full response still carries MAX_RESULT_ATTACHMENTS files.
                    omitted_files = []
                    try:
                        for name in result.output_files:
                            if len(payloads) >= MAX_RESULT_ATTACHMENTS:
                                omitted_files.append(name)
                                continue
                            try:
                                payloads.append(await session.read_file(
                                    f"{OUTPUT_DIRECTORY}/{name}", field_name="attachments", disposition_name=name,
                                ))
                            except (OSError, UnicodeError) as exc:
                                # EIO is the file helper failing, not this file: a 500, not an
                                # attachment quietly reported as omitted.
                                if isinstance(exc, OSError) and exc.errno == errno.EIO:
                                    raise
                                LOGGER.warning("Omitting unreadable result attachment %s", name)
                                omitted_files.append(name)
                    except BaseException:
                        # Each payload owns an open file; close them now rather than leave them to
                        # the garbage collector. `close()` schedules the file's closing without
                        # waiting on it, so it is safe here even during a cancellation.
                        for payload in payloads:
                            await payload.close()
                        raise
                    result_json["omitted_files"] = omitted_files
                elif file_output_mode is FileOutputMode.FILENAMES:
                    # The names cost nothing to collect - the run already listed the output
                    # directory - so they all travel uncapped, and the files themselves stay
                    # unopened.
                    result_json["output_files"] = result.output_files

                with MultipartWriter("mixed") as mpwriter:
                    result_payload = mpwriter.append_json(result_json)
                    result_payload.set_content_disposition("inline", name="result")
                    for payload in payloads:
                        mpwriter.append_payload(payload)
    except SessionNotFound:
        return web.json_response({"error": "Session not found"}, status=404)
    except SessionLockTimeout:
        return web.json_response({"error": "Session is busy"}, status=409)
    except SessionLimitReached:
        return web.json_response({"error": "Session capacity reached"}, status=503)
    except QuotaSetupFailed:
        LOGGER.exception("Failed to apply session storage quota")
        return web.json_response({"error": "Session storage quota setup failed"}, status=500)
    except ExecutionLimitReached:
        return web.json_response({"error": "Execution capacity reached"}, status=503)
    except SessionResourceLimitReached as exc:
        return web.json_response({"error": str(exc)}, status=413)
    except (FileNotFoundError, IsADirectoryError):
        return web.json_response({"error": "Invalid attachment path"}, status=400)
    finally:
        if ephemeral and session_id is not None:
            with contextlib.suppress(SessionNotFound):
                await session_manager.delete(session_id)

    return web.Response(body=mpwriter, headers=mpwriter.headers)
