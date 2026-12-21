from __future__ import annotations

import asyncio
import re
from pathlib import Path
from urllib.parse import quote

import aiofiles
import aiohttp

from src.models.github import GitHubRepository, is_valid_branch
from src.utils.naming import generate_filename

GZIP_HEADER = b"\x1f\x8b\x08"


class GitHubDownloadError(RuntimeError):
    """A GitHub download failure that can be shown to the user."""


class GitHubService:
    """Save public GitHub branch archives without cloning or extracting them."""

    def __init__(
        self,
        download_dir: Path,
        max_concurrent_operations: int = 1,
        download_timeout: int = 300,
        max_archive_size: int = 200 * 1024 * 1024,
    ) -> None:
        self.download_dir = download_dir
        self.download_timeout = download_timeout
        self.max_archive_size = max_archive_size
        self._semaphore = asyncio.Semaphore(max_concurrent_operations)
        self._running_tasks: set[asyncio.Task] = set()

    async def download_and_archive(
        self, repository: GitHubRepository, prefix: str
    ) -> str:
        task = asyncio.current_task()
        if task is not None:
            self._running_tasks.add(task)
        try:
            async with self._semaphore, asyncio.timeout(self.download_timeout):
                async with aiohttp.ClientSession(
                    headers={
                        "User-Agent": "storage-bot",
                        "Accept-Encoding": "identity",
                    },
                    timeout=aiohttp.ClientTimeout(total=None),
                    auto_decompress=False,
                ) as session:
                    branch = repository.branch or await self._default_branch(
                        session, repository
                    )
                    archive_name = self._archive_name(prefix, repository.name, branch)
                    await self._save_archive(session, repository, branch, archive_name)
                    return archive_name
        except TimeoutError as error:
            raise GitHubDownloadError("GitHub download timed out") from error
        except aiohttp.ClientError as error:
            raise GitHubDownloadError(
                "Could not complete the GitHub request"
            ) from error
        finally:
            if task is not None:
                self._running_tasks.discard(task)

    async def cancel_all_operations(self) -> None:
        tasks = list(self._running_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _archive_name(prefix: str, repository: str, branch: str) -> str:
        def label(value: str, limit: int, fallback: str) -> str:
            return re.sub(r"[^A-Za-z0-9._-]+", "_", value)[:limit] or fallback

        filename_prefix = "_".join(
            (
                label(prefix, 10, "git"),
                label(repository, 64, "repo"),
                label(branch, 64, "branch"),
            )
        )
        return generate_filename(filename_prefix, "tar.gz")

    @staticmethod
    def _check_status(response: aiohttp.ClientResponse, not_found: str) -> None:
        if response.status in {401, 404}:
            raise GitHubDownloadError(not_found)
        if response.status == 429:
            raise GitHubDownloadError("GitHub rate limit reached. Try again later")
        if response.status != 200:
            raise GitHubDownloadError(f"GitHub returned HTTP {response.status}")

    async def _default_branch(
        self, session: aiohttp.ClientSession, repository: GitHubRepository
    ) -> str:
        # Read only the Git discovery header, not a pack or the full ref list.
        # GitHub advertises the HEAD symref here without a REST API token or quota.
        url = (
            f"https://github.com/{repository.owner}/{repository.name}.git/info/refs"
            "?service=git-upload-pack"
        )
        async with session.get(url, allow_redirects=False) as response:
            self._check_status(response, "Public GitHub repository not found")
            try:
                service = await self._read_git_packet(response.content)
                if (
                    service != b"# service=git-upload-pack\n"
                    or await self._read_git_packet(response.content) != b""
                ):
                    raise ValueError("Invalid Git service header")
                head = await self._read_git_packet(response.content)
                if head == b"version 1\n":
                    head = await self._read_git_packet(response.content)
                ref, _, capabilities = head.partition(b"\0")
                if ref.endswith(b" HEAD"):
                    prefix = b"symref=HEAD:refs/heads/"
                    for capability in capabilities.split():
                        if capability.startswith(prefix):
                            branch = capability[len(prefix) :].decode()
                            if is_valid_branch(branch):
                                return branch
            except (ValueError, asyncio.IncompleteReadError) as error:
                raise GitHubDownloadError(
                    "GitHub returned invalid branch information"
                ) from error
        raise GitHubDownloadError("GitHub did not provide a valid default branch")

    @staticmethod
    async def _read_git_packet(content: aiohttp.StreamReader) -> bytes:
        header = await content.readexactly(4)
        if not re.fullmatch(rb"[0-9a-f]{4}", header):
            raise ValueError("Invalid Git packet header")
        size = int(header, 16)
        if size == 0:  # Flush packet.
            return b""
        if not 4 <= size <= 65_520:
            raise ValueError("Invalid Git packet length")
        return await content.readexactly(size - 4)

    async def _save_archive(
        self,
        session: aiohttp.ClientSession,
        repository: GitHubRepository,
        branch: str,
        archive_name: str,
    ) -> None:
        # Request refs/heads explicitly: a tag of the same name is not a branch.
        url = (
            f"https://codeload.github.com/{repository.owner}/{repository.name}"
            f"/tar.gz/refs/heads/{quote(branch, safe='/')}"
        )
        size_error = f"GitHub archive exceeds the {self.max_archive_size:,}-byte limit"
        async with session.get(url, allow_redirects=False) as response:
            self._check_status(response, "Public GitHub repository or branch not found")
            if (
                response.content_length is not None
                and response.content_length > self.max_archive_size
            ):
                raise GitHubDownloadError(size_error)

            try:
                header = await response.content.readexactly(len(GZIP_HEADER))
            except asyncio.IncompleteReadError as error:
                raise GitHubDownloadError(
                    "GitHub did not return a gzip archive"
                ) from error
            if header != GZIP_HEADER:
                raise GitHubDownloadError("GitHub did not return a gzip archive")
            size = len(header)
            if size > self.max_archive_size:
                raise GitHubDownloadError(size_error)

            self.download_dir.mkdir(parents=True, exist_ok=True)
            destination = self.download_dir / archive_name
            partial_path = destination.with_suffix(".gz.part")
            partial_path.touch(exist_ok=False)
            try:
                async with aiofiles.open(partial_path, "r+b") as output:
                    await output.write(header)
                    async for chunk in response.content.iter_chunked(256 * 1024):
                        size += len(chunk)
                        if size > self.max_archive_size:
                            raise GitHubDownloadError(size_error)
                        await output.write(chunk)
                partial_path.replace(destination)
            finally:
                partial_path.unlink(missing_ok=True)
