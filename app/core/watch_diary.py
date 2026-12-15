"""Fixed GitHub identity for the owner-only Watch inbox."""

REPOSITORY = "markmalina/Diary"
REPOSITORY_ID = 1336157811
OWNER_ID = 23397294
_LEGACY_REPOSITORY = "markmalina/mark"


def diary_issue_url(number: int) -> str:
    return f"https://github.com/{REPOSITORY}/issues/{number}"


def diary_issue_number(url: str | None) -> int | None:
    """Accept persisted links from before the rename without following redirects."""
    for repository in (REPOSITORY, _LEGACY_REPOSITORY):
        prefix = f"https://github.com/{repository}/issues/"
        if url is not None and url.startswith(prefix):
            number = url[len(prefix):]
            if (
                1 <= len(number) <= 10
                and number.isascii()
                and number.isdecimal()
                and not number.startswith("0")
            ):
                return int(number)
    return None
