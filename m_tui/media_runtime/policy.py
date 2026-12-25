from __future__ import annotations

_MAX_MEDIA_DOWNLOAD_ATTEMPTS = 3


_MEDIA_WORK_WINDOW = 36


_UNKNOWN_ATTACHMENT_ERROR = "unknown attachment for this conversation"


def _is_unknown_attachment_error(error: Exception) -> bool:
    return _UNKNOWN_ATTACHMENT_ERROR in str(error).casefold()
