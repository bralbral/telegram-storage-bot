from __future__ import annotations

from collections.abc import Awaitable
from typing import Any, Callable

from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.types import Message

from src.logging_config import get_logger
from src.models.github import is_git_download_command

logger = get_logger(__name__)


class PrefixValidationMiddleware(BaseMiddleware):
    """Middleware that validates prefix requirement for file and docker operations."""

    __slots__ = ()

    def __init__(self) -> None:
        pass

    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        """Validate that user has prefix for file and docker operations."""
        # Check if this is a file or docker pull operation
        has_file = any(
            [
                event.document,
                event.photo,
                event.video,
                event.audio,
                event.voice,
                event.animation,
            ],
        )

        is_docker_pull = False
        if event.text and event.text.strip().lower().startswith("docker pull"):
            is_docker_pull = True

        is_pip_download = bool(
            event.text and event.text.strip().lower().startswith("pip download ")
        )
        is_apt_download = bool(
            event.text and event.text.strip().lower().startswith("apt download ")
        )

        is_git_download = is_git_download_command(event.text)
        is_text_operation = bool(event.text and event.text.strip() == "/text")
        is_web_link = bool(
            event.text
            and event.text.strip().lower().startswith(("http://", "https://"))
        )

        # All users need a prefix for file and download operations.
        if (
            has_file
            or is_docker_pull
            or is_pip_download
            or is_apt_download
            or is_git_download
            or is_text_operation
            or is_web_link
        ) and not data.get("has_prefix", False):
            logger.info(
                "Action denied because prefix is not set",
                action=(
                    "file_upload"
                    if has_file
                    else "docker_pull"
                    if is_docker_pull
                    else "pip_download"
                    if is_pip_download
                    else "apt_download"
                    if is_apt_download
                    else "git_download"
                    if is_git_download
                    else "text"
                    if is_text_operation
                    else "web_link"
                ),
                user_id=event.from_user.id,
            )
            await event.answer("❌ Set your prefix first with /set_prefix")
            return

        return await handler(event, data)
