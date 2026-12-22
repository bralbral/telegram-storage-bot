import asyncio
import io
import re
import tarfile
from pathlib import Path

import aiohttp
import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update

from src.handlers.github import parse_git_download, register_github_handlers
from src.handlers.links import URL_PATTERN
from src.middlewares.prefix_validation import PrefixValidationMiddleware
from src.models.github import GitHubRepository
from src.services.github_service import GitHubDownloadError, GitHubService

GITHUB_URL = "https://github.com/bralbral/k8s-airgap"
GIT_DISCOVERY_URL = f"{GITHUB_URL}.git/info/refs?service=git-upload-pack"
ARCHIVE_URL = "https://codeload.github.com/bralbral/k8s-airgap/tar.gz/refs/heads/"


def test_parse_repository_and_branch_urls() -> None:
    assert parse_git_download(f"git download {GITHUB_URL}") == GitHubRepository(
        "bralbral", "k8s-airgap"
    )
    assert parse_git_download(f"git download {GITHUB_URL}/tree/otus").branch == "otus"
    assert (
        parse_git_download(f"Git\tDownload {GITHUB_URL}/tree/feature%2Ffoo").branch
        == "feature/foo"
    )


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://github.com.evil.example/owner/repo",
        "https://github.com@evil.example/owner/repo",
        "https://github.com:443/owner/repo",
        "http://github.com/owner/repo",
        "https://github.com/owner/..",
        f"{GITHUB_URL}/blob/main/README.md",
        f"{GITHUB_URL}/releases/latest",
        f"{GITHUB_URL}/tree/",
        f"{GITHUB_URL}/tree/foo/%2e%2e/bar",
        f"{GITHUB_URL}/tree/main?ref=other",
        f"{GITHUB_URL} --ref other",
    ],
)
def test_parse_git_download_rejects_other_urls_and_extra_arguments(url: str) -> None:
    with pytest.raises(ValueError):
        parse_git_download(f"git download {url}")


@pytest.fixture
def archive_bytes() -> bytes:
    buffer = io.BytesIO()
    body = b"source file"
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        entry = tarfile.TarInfo("k8s-airgap-otus/subdir/source.txt")
        entry.size = len(body)
        archive.addfile(entry, io.BytesIO(body))
    return buffer.getvalue()


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"",
        content_length: int | None = None,
        pause: asyncio.Event | None = None,
    ) -> None:
        self.status = status
        self.body = io.BytesIO(body)
        self.content = self
        self.content_length = content_length
        self.pause = pause

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *_: object) -> None:
        pass

    async def readexactly(self, count: int) -> bytes:
        chunk = self.body.read(count)
        if len(chunk) < count:
            raise asyncio.IncompleteReadError(chunk, count)
        return chunk

    async def iter_chunked(self, _: int):
        if self.pause is not None:
            self.pause.set()
            await asyncio.Future()
        while chunk := self.body.read(8):
            yield chunk


@pytest.fixture
def responses(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeResponse]:
    routes: dict[str, FakeResponse] = {}

    class FakeSession:
        def __init__(self, **options: object) -> None:
            assert options["auto_decompress"] is False

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *_: object) -> None:
            pass

        def get(self, url: str, *, allow_redirects: bool) -> FakeResponse:
            assert allow_redirects is False
            return routes.pop(url)

    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
    return routes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url_suffix", "branch", "filename_branch"),
    [("", "stable", "stable"), ("/tree/feature/foo", "feature/foo", "feature_foo")],
)
async def test_saves_archive_as_received(
    responses: dict[str, FakeResponse],
    tmp_path: Path,
    archive_bytes: bytes,
    url_suffix: str,
    branch: str,
    filename_branch: str,
) -> None:
    if not url_suffix:
        head = (
            b"0" * 40 + f" HEAD\0symref=HEAD:refs/heads/{branch} agent=git\n".encode()
        )
        discovery = (
            b"001e# service=git-upload-pack\n0000"
            + f"{len(head) + 4:04x}".encode()
            + head
        )
        responses[GIT_DISCOVERY_URL] = FakeResponse(body=discovery)
    responses[ARCHIVE_URL + branch] = FakeResponse(body=archive_bytes)
    target = parse_git_download(f"git download {GITHUB_URL}{url_suffix}")

    name = await GitHubService(tmp_path).download_and_archive(target, "myprefix")

    assert re.fullmatch(
        rf"myprefix_k8s-airgap_{filename_branch}_\d{{8}}_\d{{6}}_[0-9a-f]{{8}}\.tar\.gz",
        name,
    )
    assert (tmp_path / name).read_bytes() == archive_bytes
    assert list(tmp_path.iterdir()) == [tmp_path / name]
    assert not responses


@pytest.mark.asyncio
@pytest.mark.parametrize("content_length", [None, 1000])
async def test_oversized_download_leaves_no_file(
    responses: dict[str, FakeResponse],
    tmp_path: Path,
    archive_bytes: bytes,
    content_length: int | None,
) -> None:
    responses[ARCHIVE_URL + "otus"] = FakeResponse(
        body=archive_bytes, content_length=content_length
    )
    target = parse_git_download(f"git download {GITHUB_URL}/tree/otus")

    with pytest.raises(GitHubDownloadError, match="limit"):
        await GitHubService(tmp_path, max_archive_size=16).download_and_archive(
            target, "prefix"
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_missing_branch_does_not_fall_back_to_default(
    responses: dict[str, FakeResponse], tmp_path: Path
) -> None:
    responses[ARCHIVE_URL + "missing"] = FakeResponse(status=404)
    target = parse_git_download(f"git download {GITHUB_URL}/tree/missing")

    with pytest.raises(GitHubDownloadError, match="branch not found"):
        await GitHubService(tmp_path).download_and_archive(target, "prefix")
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_shutdown_cleans_up_partial_archive(
    responses: dict[str, FakeResponse], tmp_path: Path, archive_bytes: bytes
) -> None:
    writing = asyncio.Event()
    responses[ARCHIVE_URL + "otus"] = FakeResponse(body=archive_bytes, pause=writing)
    target = parse_git_download(f"git download {GITHUB_URL}/tree/otus")
    service = GitHubService(tmp_path)

    job = asyncio.create_task(service.download_and_archive(target, "prefix"))
    try:
        await asyncio.wait_for(writing.wait(), 2)
        assert len(list(tmp_path.glob("*.part"))) == 1
    finally:
        await service.cancel_all_operations()
    assert job.cancelled()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_dispatch_requires_prefix_and_leaves_bare_links_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    replies: list[str] = []
    downloaded: list[tuple[GitHubRepository, str]] = []
    service = GitHubService(tmp_path)

    async def fake_download(repository: GitHubRepository, prefix: str) -> str:
        downloaded.append((repository, prefix))
        return "myprefix_k8s-airgap_otus_example.tar.gz"

    async def capture_reply(_bot, method, **_kwargs):
        replies.append(method.text)

    monkeypatch.setattr(service, "download_and_archive", fake_download)
    monkeypatch.setattr(Bot, "__call__", capture_reply)
    dp = Dispatcher()
    dp.message.outer_middleware(PrefixValidationMiddleware())
    register_github_handlers(dp, service)

    @dp.message(lambda message: bool(URL_PATTERN.fullmatch(message.text or "")))
    async def snapshot(_message) -> None:
        replies.append("snapshot")

    async def send(bot: Bot, text: str, prefix: str = "") -> None:
        update = Update.model_validate(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "date": 1,
                    "chat": {"id": 1, "type": "private"},
                    "from": {"id": 1, "is_bot": False, "first_name": "Test"},
                    "text": text,
                },
            },
            context={"bot": bot},
        )
        await dp.feed_update(
            bot, update, user_data=(prefix, False), has_prefix=bool(prefix)
        )

    branch_url = f"{GITHUB_URL}/tree/otus"
    async with Bot("123:TEST") as bot:
        await send(bot, f"git download {branch_url}")
        assert "/set_prefix" in replies[-1]
        assert not downloaded
        await send(bot, f"git download {branch_url}", "myprefix")
        assert downloaded == [
            (GitHubRepository("bralbral", "k8s-airgap", "otus"), "myprefix")
        ]
        assert (
            replies[-1]
            == "✅ GitHub archive saved: myprefix_k8s-airgap_otus_example.tar.gz"
        )
        await send(bot, branch_url, "myprefix")
        assert replies[-1] == "snapshot"
