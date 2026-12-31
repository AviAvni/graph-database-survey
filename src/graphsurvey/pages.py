"""Reads the pages that entries link to and looks for the passages quoted from them."""

import base64
import html
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from .models import Works
from .sources import GitHub, SourceError

GONE = object()
SECOND_LOOK = 10  # seconds. GitHub sometimes answers 404 for a page that exists.
REPO = r"https://github\.com/([^/]+/[^/]+)"
SAME = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "\u200b": ""})


def plain(text: str) -> str:
    """Drops markup, spacing and typographic quotes, which differ between a page and its source."""
    text = re.sub(r"[*_`\\|]", "", html.unescape(text))
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", "", text.translate(SAME)).lower()


def _visible(page: str) -> str:
    if "<html" not in page[:3000].lower():
        return page
    page = re.sub(r"(?s)<(script|style)\b.*?</\1>", " ", page)
    return re.sub(r"<[^>]+>", " ", page)


BROWSER = "Mozilla/5.0 (compatible; link-check)"


def _get(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": BROWSER})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8", "replace")


def _raw(repo: str, path: str) -> str:
    """A file's content. A tag or branch with a slash in its name has to be spelled out."""
    host = f"https://raw.githubusercontent.com/{repo}"
    for ref in ("", "refs/tags/"):
        try:
            return _get(f"{host}/{ref}{path}")
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
    return _get(f"{host}/refs/heads/{path}")


class Pages:
    """Without a GitHub token, README files and releases are only checked for existence."""

    def __init__(self, github: GitHub | None):
        self._github = github
        self._read = lru_cache(maxsize=None)(self._fetch)

    def is_gone(self, url: str) -> bool:
        """True only when the server says so. Timeouts and blocks do not count."""
        return self._read(url.split("#")[0]) is GONE

    def lacks(self, url: str, quote: str) -> bool:
        """True only when the page was read and the passage is not on it."""
        text = self._read(url.split("#")[0])
        return isinstance(text, str) and plain(quote) not in text

    def _fetch(self, url: str) -> str | object | None:
        """The page's text, GONE if it was missing twice, or None if it could not be read."""
        found = self._look(url)
        if found is GONE:
            time.sleep(SECOND_LOOK)
            found = self._look(url)
        return found

    def _look(self, url: str) -> str | object | None:
        try:
            if file := re.fullmatch(REPO + r"/blob/(.+)", url):
                return plain(_raw(file[1], file[2]))
            readme = re.fullmatch(REPO + "/?", url)
            release = re.fullmatch(REPO + r"/releases/tag/(.+)", url)
            if not (readme or release):
                return plain(_visible(_get(url)))
            if not self._github:
                _get(url)
                return None
            if readme:
                found, _ = self._github.request("GET", f"/repos/{readme[1]}/readme")
                return plain(base64.b64decode(found["content"]).decode("utf-8", "replace"))
            path = f"/repos/{release[1]}/releases/tags/{release[2]}"
            found, _ = self._github.request("GET", path)
            files = [asset["name"] for asset in found["assets"]]
            return plain(" ".join([found["body"] or "", *files]))
        except urllib.error.HTTPError as error:
            return GONE if error.code in (404, 410) else None
        except SourceError as error:
            return GONE if error.status in (404, 410) else None
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError):
            return None


def wrong_lines(works: Works, read: Callable[[str, str], str] = _raw) -> list[str]:
    """The cited lines that do not stand in their file at that place."""
    files = sorted(
        {(item.repo or works.repo, item.ref or works.ref, item.file) for item in works.code}
    )
    with ThreadPoolExecutor(8) as pool:
        texts = dict(
            zip(files, pool.map(lambda f: read(f[0], f"{f[1]}/{f[2]}"), files), strict=True)
        )
    problems = []
    for item in works.code:
        found = texts[item.repo or works.repo, item.ref or works.ref, item.file].splitlines()
        cited = item.text.rstrip("\n").splitlines()
        there = found[item.line - 1 : item.line - 1 + len(cited)]
        # The first and last line can be parts of theirs. The rest stand as they are.
        if len(there) < len(cited) or any(
            want.strip() not in line for want, line in zip(cited, there, strict=True)
        ):
            problems.append(f"{item.file} line {item.line}: {cited[0].strip()}")
    return problems
