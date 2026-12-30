"""Unit tests for markdown-aware Discord message splitter."""

from __future__ import annotations

import pytest

from herdr_discord.utils.message_splitter import next_fence, should_attach_markdown, split_message


def test_short_message_not_split() -> None:
    msg = "Hello, world!"
    assert split_message(msg, max_len=2000) == [msg]
    assert split_message("", max_len=2000) == []


def test_split_preserves_fenced_code_blocks() -> None:
    code_lines = [f"print('line {i}')" for i in range(40)]
    text = "Intro paragraph.\n\n```python\n" + "\n".join(code_lines) + "\n```\n\nOutro."
    chunks = split_message(text, max_len=250)

    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 250
        # Every chunk must have balanced ``` fences
        assert chunk.count("```") % 2 == 0

    assert any(c.startswith("```python\n") for c in chunks[1:])


def test_should_attach_markdown_threshold() -> None:
    assert should_attach_markdown("a" * 8000) is False
    assert should_attach_markdown("a" * 8001) is True


def _is_balanced(chunk: str) -> bool:
    fence = None
    for line in chunk.split("\n"):
        fence = next_fence(line, fence)
    return fence is None


@pytest.mark.parametrize(
    "text",
    [
        "````md\n" + "```python\ncode\n```\n" * 40 + "````\nend",
        "~~~\n" + "```\nline\n" * 40 + "~~~\nend",
        "```md\n" + "x\n" * 100 + "```python\n" + "y\n" * 100 + "```\nend",
        "```\n" + "x" * 900 + "\n```",
        "- item\n    ```py\n" + "    a = 1\n" * 60 + "    ```\nend",
    ],
    ids=["four-backticks", "tildes", "info-string-is-not-a-closer", "long-line", "indented"],
)
def test_every_chunk_is_balanced(text: str) -> None:
    chunks = split_message(text, max_len=250)
    assert len(chunks) > 1
    assert all(len(c) <= 250 for c in chunks)
    assert all(_is_balanced(c) for c in chunks)


def test_blank_lines_in_code_survive_splitting() -> None:
    text = "```py\n" + "a = 1\n\n    b = 2\n" * 60 + "```"
    chunks = split_message(text, max_len=250)
    code = [line for c in chunks for line in c.split("\n") if not line.startswith("```")]
    assert "\n".join(code) == ("a = 1\n\n    b = 2\n" * 60).rstrip("\n")


def test_whitespace_only_text_has_no_chunks() -> None:
    assert split_message(" \n" * 2000) == []
