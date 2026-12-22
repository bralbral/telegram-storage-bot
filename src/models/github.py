from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

OWNER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,100}")


def is_git_download_command(text: str | None) -> bool:
    return (text or "").lower().split(maxsplit=2)[:2] == ["git", "download"]


def is_valid_branch(branch: str) -> bool:
    """Check Git branch syntax and reject ambiguous URL path components."""
    return (
        bool(branch)
        and not branch.startswith("-")
        and not branch.endswith(".")
        and ".." not in branch
        and "@{" not in branch
        and not any(
            ord(char) <= 32 or ord(char) == 127 or char in "~^:?*[\\" for char in branch
        )
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in branch.split("/")
        )
    )


@dataclass(frozen=True)
class GitHubRepository:
    owner: str
    name: str
    branch: str | None = None

    @classmethod
    def from_url(cls, url: str) -> GitHubRepository:
        usage = (
            "Use an HTTPS GitHub repository or branch URL: "
            "https://github.com/owner/repo or https://github.com/owner/repo/tree/branch"
        )
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
            raise ValueError(usage)
        try:
            parsed = urlsplit(url)
        except ValueError as error:
            raise ValueError(usage) from error
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() != "github.com"
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(usage)

        parts = parsed.path.split("/", maxsplit=4)
        if len(parts) < 3:
            raise ValueError(usage)
        _, owner, name, *tail = parts
        if (
            not OWNER_PATTERN.fullmatch(owner)
            or not REPOSITORY_PATTERN.fullmatch(name)
            or name in {".", ".."}
            or name.lower().endswith(".git")
        ):
            raise ValueError(usage)
        if not tail or tail == [""]:
            return cls(owner, name)
        if len(tail) != 2 or tail[0] != "tree":
            raise ValueError(usage)

        try:
            branch = unquote(tail[1], errors="strict")
        except UnicodeDecodeError as error:
            raise ValueError("Invalid GitHub branch name") from error
        if not is_valid_branch(branch):
            raise ValueError("Invalid GitHub branch name")
        return cls(owner, name, branch)
