from __future__ import annotations

from typing import Any

from aiogram import F
from aiogram.types import Message

from src.logging_config import get_logger
from src.models.github import GitHubRepository, is_git_download_command
from src.services.github_service import GitHubDownloadError, GitHubService

logger = get_logger(__name__)


def parse_git_download(text: str) -> GitHubRepository:
    parts = text.split()
    if len(parts) != 3 or not is_git_download_command(text):
        raise ValueError(
            "Usage: git download https://github.com/owner/repo[/tree/branch]"
        )
    return GitHubRepository.from_url(parts[2])


def register_github_handlers(dp: Any, github_service: GitHubService) -> None:
    async def handle_git_download(message: Message, **kwargs: Any) -> None:
        try:
            repository = parse_git_download(message.text or "")
        except ValueError as error:
            await message.reply(f"❌ {error}")
            return

        user_data = kwargs.get("user_data", ("", False))
        await message.reply("📦 Downloading the GitHub source archive…")
        try:
            archive_name = await github_service.download_and_archive(
                repository, user_data[0]
            )
        except GitHubDownloadError as error:
            await message.reply(f"❌ {error}")
            return
        except OSError:
            logger.exception("Could not save GitHub archive")
            await message.reply("❌ Could not save the GitHub archive to disk")
            return

        logger.info("GitHub archive saved", archive=archive_name)
        await message.reply(f"✅ GitHub archive saved: {archive_name}")

    dp.message.register(handle_git_download, F.text.func(is_git_download_command))
