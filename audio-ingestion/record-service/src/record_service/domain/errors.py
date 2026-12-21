"""Errors that cross use-case boundaries, and how to name a failure in logs."""

from __future__ import annotations


class PartUploadError(Exception):
    """A part could not be stored after every retry. Already logged where raised."""


def error_code(exc: BaseException) -> str:
    """The S3 error code (e.g. XMinioStorageFull) when there is one, else the exception type.

    Duck-typed on botocore's ClientError.response so the application layer
    does not depend on botocore.
    """
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code:
            return str(code)
    return type(exc).__name__
