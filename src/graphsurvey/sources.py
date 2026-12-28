"""Everything that talks to the network or runs git."""

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.github.com"


class SourceError(Exception):
    """A source could not be read. The message ends up in the report."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _run(*command: str, timeout: int) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, check=True, timeout=timeout, env=env
        )
    except subprocess.CalledProcessError as error:
        lines = error.stderr.strip().splitlines() or ["no error message"]
        raise SourceError(f"git {command[1]}: {lines[-1]}") from error
    except subprocess.TimeoutExpired as error:
        raise SourceError(f"git {command[1]}: no answer in {timeout} seconds") from error
    return done.stdout


class GitHub:
    def __init__(self, token: str, attempts: int = 3, pause: float = 2.0):
        self._token = token
        self._attempts = attempts
        self._pause = pause

    def request(self, method: str, path: str, body: dict | None = None):
        """Returns (parsed body, headers). Retries when the server or the network fails."""
        request = urllib.request.Request(
            f"{API}{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "graphsurvey",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        # Repeating a write could create things twice, so only reads are retried.
        attempts = self._attempts if method == "GET" or path == "/graphql" else 1
        for attempt in range(1, attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return json.loads(response.read() or "null"), response.headers
            except urllib.error.HTTPError as error:
                problem = f"GitHub answered {error.code} for {path.split('?')[0]}"
                if error.code < 500 and error.code != 429:
                    raise SourceError(problem, error.code) from error
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as error:
                problem = f"GitHub could not be reached: {getattr(error, 'reason', error)}"
            if attempt < attempts:
                time.sleep(self._pause * attempt)
        raise SourceError(problem)

    def graphql(self, query: str, **variables: str | None) -> dict:
        body, _ = self.request("POST", "/graphql", {"query": query, "variables": variables})
        if body.get("errors"):
            raise SourceError(f"GitHub: {body['errors'][0]['message']}")
        return body["data"]

    def count(self, path: str) -> int:
        """Number of items in a list, read from the last page number."""
        items, headers = self.request("GET", f"{path}?per_page=1")
        last = re.search(r'[?&]page=(\d+)[^>]*>; rel="last"', headers.get("Link") or "")
        return int(last[1]) if last else len(items or [])


def tags(repo: str) -> list[str]:
    output = _run("git", "ls-remote", "--tags", "--refs", f"https://github.com/{repo}", timeout=60)
    return [line.split("refs/tags/", 1)[1] for line in output.splitlines()]


def clone(repo: str, folder: Path) -> str:
    """Fetches only the newest commit and returns its id."""
    _run(
        "git", "clone", "--quiet", "--depth", "1", "--no-tags",
        f"https://github.com/{repo}", str(folder), timeout=600,
    )  # fmt: skip
    return _run("git", "-C", str(folder), "rev-parse", "HEAD", timeout=30).strip()
