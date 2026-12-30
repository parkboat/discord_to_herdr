"""Markdown-aware Discord message splitter respecting the 2000-char limit."""

from __future__ import annotations

import re
from dataclasses import dataclass

_FENCE_RE = re.compile(r"^(\s{0,40})(`{3,}|~{3,})(.*)$")
_MAX_INFO_LEN = 40


@dataclass(frozen=True, slots=True)
class Fence:
    """An open fenced code block."""

    indent: str
    marker: str
    info: str

    @property
    def opener(self) -> str:
        return f"{self.indent}{self.marker}{self.info}"

    @property
    def closer(self) -> str:
        return f"{self.indent}{self.marker}"


def should_attach_markdown(text: str, threshold: int = 8000) -> bool:
    """Return True when response length exceeds the inline threshold."""
    return len(text) > threshold


def next_fence(line: str, current: Fence | None) -> Fence | None:
    """Return the fence state after a line, following CommonMark open/close rules."""
    match = _FENCE_RE.match(line)
    if match is None:
        return current
    indent, marker, info = match.group(1), match.group(2), match.group(3).strip()

    if current is None:
        # A backtick fence cannot have backticks in its info string
        if marker[0] == "`" and "`" in info:
            return None
        return Fence(indent, marker, info[:_MAX_INFO_LEN])

    closes = (
        marker[0] == current.marker[0]
        and len(marker) >= len(current.marker)
        and not info
        and len(indent) <= len(current.indent) + 3
    )
    return None if closes else current


def split_message(text: str, max_len: int = 2000) -> list[str]:
    """Split text into chunks <= max_len, closing and reopening code fences as needed."""
    if not text.strip():
        return []
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    lines: list[str] = []
    length = 0
    has_content = False
    fence: Fence | None = None

    def flush() -> None:
        nonlocal lines, length, has_content
        body = "\n".join(lines)
        if has_content and body.strip():
            chunks.append(f"{body}\n{fence.closer}" if fence else body)
        lines = [fence.opener] if fence else []
        length = len(fence.opener) if fence else 0
        has_content = False

    def room(after: Fence | None) -> int:
        # Space left for one more line, keeping room for the closing fence
        reserve = len(after.closer) + 1 if after else 0
        return max_len - length - (1 if lines else 0) - reserve

    def append(line: str) -> None:
        nonlocal length, has_content
        length += len(line) + (1 if lines else 0)
        lines.append(line)
        has_content = True

    for line in text.split("\n"):
        after = next_fence(line, fence)
        opens_block = fence is None and after is not None
        # Do not leave a freshly opened block dangling at the end of a chunk
        needed = len(line) + (min(100, max_len // 4) if opens_block else 0)
        if needed > room(after) and has_content:
            flush()

        while len(line) > room(after):
            limit = max(1, room(after))
            cut = line.rfind(" ", limit // 2, limit) + 1 or limit
            append(line[:cut])
            line = line[cut:]
            flush()

        append(line)
        fence = after

    if has_content:
        # Text that ends inside an open fence still gets a balanced last chunk
        flush()
    return chunks
