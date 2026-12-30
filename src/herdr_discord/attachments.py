"""Stores images sent on Discord so that agents can open them by path."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path

import discord

logger = logging.getLogger(__name__)

IMAGE_SUFFIXES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_STORED_IMAGES = 20


class AttachmentError(RuntimeError):
    """Raised when an image could not be stored."""


def image_suffix(attachment: discord.Attachment) -> str | None:
    """Return the file suffix for a supported image, or None for anything else."""
    kind = (attachment.content_type or "").split(";")[0].strip().lower()
    return IMAGE_SUFFIXES.get(kind)


def with_images(text: str, paths: Sequence[Path]) -> str:
    """Add the stored image paths to a prompt."""
    if not paths:
        return text
    listing = "\n".join(f"- {path}" for path in paths)
    note = f"Images attached to this message (open and look at them):\n{listing}"
    return f"{text}\n\n{note}" if text else note


class AttachmentStore:
    """Private folder of recently received images."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    async def save_images(
        self, message_id: int, images: Sequence[discord.Attachment]
    ) -> list[Path]:
        """Download images and return their paths. Either all of them are stored or none."""
        paths: list[Path] = []
        try:
            await asyncio.to_thread(self._prepare)
            for index, image in enumerate(images, start=1):
                if image.size > MAX_IMAGE_BYTES:
                    raise AttachmentError("an image is larger than 20 MB")
                # The original file name is untrusted and therefore not used
                path = self.folder / f"{message_id}-{index}{image_suffix(image) or ''}"
                paths.append(path)
                await image.save(path)
        except (discord.DiscordException, OSError, AttachmentError) as exc:
            for path in paths:
                path.unlink(missing_ok=True)
            logger.warning("Could not store an image: %s", exc)
            reason = str(exc) if isinstance(exc, AttachmentError) else "the download failed"
            raise AttachmentError(reason) from exc
        try:
            await asyncio.to_thread(self._drop_oldest)
        except OSError as exc:
            logger.warning("Could not delete old images: %s", exc)
        return paths

    def _prepare(self) -> None:
        """Create the folder for this user only."""
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _drop_oldest(self) -> None:
        """Keep only the newest images."""
        images = [p for p in self.folder.iterdir() if p.suffix in IMAGE_SUFFIXES.values()]
        images.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in images[MAX_STORED_IMAGES:]:
            path.unlink(missing_ok=True)
