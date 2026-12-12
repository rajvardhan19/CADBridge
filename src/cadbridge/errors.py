"""Error types whose messages are safe and useful to show to the model and the user.

Every message here is written in plain language. Messages never include secrets,
file contents, or details about files outside the configured root folder.
"""

from __future__ import annotations

NOT_FOUND_MESSAGE = (
    "File not found. It does not exist in the configured drawings folder, or this server "
    "is not allowed to read it. Use list_drawings to get valid file ids."
)


class CADBridgeError(Exception):
    """Base class for expected failures. `message` is shown to the client verbatim."""

    code = "error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ConfigError(CADBridgeError):
    code = "config_error"


class InvalidArgumentError(CADBridgeError):
    code = "invalid_argument"


class NotFoundError(CADBridgeError):
    """Raised for missing files *and* for anything outside the root, so the two look the same."""

    code = "not_found"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or NOT_FOUND_MESSAGE)


class UnsupportedFileError(CADBridgeError):
    code = "unsupported_file"


class FileTooLargeError(CADBridgeError):
    code = "file_too_large"

    def __init__(self, size: int | None, limit: int) -> None:
        limit_mb = limit / (1024 * 1024)
        if size is not None:
            text = (
                f"The file is too large to process ({size / (1024 * 1024):.1f} MB). "
                f"This server's limit is {limit_mb:.0f} MB (MAX_FILE_SIZE_MB)."
            )
        else:
            text = f"The file is larger than this server's {limit_mb:.0f} MB limit (MAX_FILE_SIZE_MB)."
        super().__init__(text)


class ConverterMissingError(CADBridgeError):
    code = "converter_missing"


class ConversionError(CADBridgeError):
    code = "conversion_failed"


class UnsupportedDWGVersionError(CADBridgeError):
    code = "unsupported_dwg_version"


class InvalidDrawingError(CADBridgeError):
    code = "invalid_drawing"


class ProviderNotConfiguredError(CADBridgeError):
    code = "provider_not_configured"


class UpstreamError(CADBridgeError):
    """The storage service failed or refused the server's own credentials."""

    code = "storage_unavailable"


class RenderError(CADBridgeError):
    code = "render_failed"
