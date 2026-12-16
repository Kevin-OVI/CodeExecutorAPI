import enum
import json
import posixpath

from aiohttp import hdrs
from aiohttp.web import HTTPBadRequest

from .languages import LANGUAGES


class ValidationError(HTTPBadRequest):
    """A 400 carrying the same `{"error": ...}` body every other response on the API uses.

    Subclassing the aiohttp exception lets validation raise from frames well below a handler
    and still reach the client as a 400 rather than a 500. A bare `HTTPBadRequest` would do
    that much but answer in aiohttp's default HTML.
    """

    def __init__(self, message: str, headers=None):
        if headers is None:
            headers = {}
        headers[hdrs.CONTENT_TYPE] = "application/json"
        super().__init__(headers=headers, text=json.dumps({"error": message}))
        self.message = message


def normalize_sub_path(filename: str) -> str:
    # A NUL cannot survive the syscall that would open the path: os.open raises ValueError,
    # not OSError, so it escapes the handlers' except chains and becomes a 500. Reject it
    # here, where every path on every surface passes through.
    if "\x00" in filename:
        raise ValidationError("Invalid file path: null bytes are not allowed")
    normalized = posixpath.normpath(filename.lstrip("/"))
    if normalized in ("", ".", "..") or normalized.startswith("../"):
        raise ValidationError("Invalid file path: cannot access a path higher than the root")
    return normalized


def validate_language(language: str | None):
    if language is None:
        raise ValidationError("Missing 'language' field")
    if language not in LANGUAGES.keys():
        raise ValidationError(f"Language {language} is unsupported")


def validate_code(code: str | None):
    if code is None:
        raise ValidationError("Missing 'code' field")
    if "\x00" in code:
        raise ValidationError("Null bytes are not allowed in code")


def parse_internet_access(value: str | None) -> bool:
    """Turn the optional `internet_access` field into whether the container gets a network.

    Absent means the sandbox's default - the configured network - so an existing client that
    has never heard of the field keeps the behaviour it had. Anything but the two literals is
    refused rather than guessed at: a client asking for no network must not silently get one.
    """
    if value is None:
        return True
    if value == "true":
        return True
    if value == "false":
        return False
    raise ValidationError("'internet_access' must be 'true' or 'false'")


class FileOutputMode(enum.StrEnum):
    """What the execute response carries for the files of the session's output directory."""

    NONE = "none"
    FILENAMES = "filenames"
    FULL = "full"


def parse_output_files_mode(value: str | None) -> FileOutputMode:
    """Turn the optional `output_files_mode` field into what the response carries of the run's files.

    Absent means the historical behaviour - names and content - so an existing client that
    has never heard of the field keeps the response it always got. Anything but the three
    literals is refused rather than guessed at: a client asking for names only must not
    silently pay for the content anyway.
    """
    if value is None:
        return FileOutputMode.FULL
    try:
        return FileOutputMode(value)
    except ValueError:
        raise ValidationError("'output_files_mode' must be 'none', 'filenames' or 'full'") from None
