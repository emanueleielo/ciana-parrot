"""Shared utility functions."""

import os
import tempfile
from pathlib import Path


def atomic_write_text(path: str | Path, text: str) -> None:
    """Write *text* to *path* atomically (temp file + os.replace).

    A crash or full disk mid-write leaves the previous file intact instead
    of a truncated JSON document that can no longer be loaded.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

# Default limits for tool result truncation
TOOL_RESULT_MAX_LINES = 80
TOOL_RESULT_MAX_CHARS = 12000


def truncate_text(text: str,
                  max_chars: int = TOOL_RESULT_MAX_CHARS,
                  max_lines: int = TOOL_RESULT_MAX_LINES) -> str:
    """Truncate text by line count and character count, with context."""
    lines = text.splitlines()
    truncated = False

    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True

    result = "\n".join(lines)
    if len(result) > max_chars:
        cut = result.rfind("\n", 0, max_chars)
        if cut == -1:
            cut = max_chars
        result = result[:cut]
        truncated = True

    if truncated:
        total_lines = text.count("\n") + 1
        omitted_lines = total_lines - result.count("\n") - 1
        omitted_chars = len(text) - len(result)
        result = (result.rstrip()
                  + f"\n... ({omitted_lines} more lines, "
                    f"{omitted_chars} more chars omitted)")
    return result
