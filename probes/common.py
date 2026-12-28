"""Runs the probes of one system. A probe confirms the value recorded in systems/<id>.yaml,
whatever it is: for a "no" or "partial" it shows what is missing."""

import hashlib
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

PROBES: dict[str, Callable] = {}


def probe(function: Callable) -> Callable:
    """Registers a probe. Its name must be a feature id from features.yaml."""
    PROBES[function.__name__] = function
    return function


# How an encrypted port turns away a client that does not encrypt. It differs between systems.
PLAIN_TEXT = ("RemoteDisconnected", "ConnectionReset", "BadStatusLine", "HTTP Error 400")


def refused(run: Callable, *reasons: str) -> None:
    """Checks that the database refuses something, and for one of the expected reasons."""
    assert reasons and all(reasons), "say which error is expected"
    try:
        run()
    except Exception as error:
        found = f"{type(error).__name__}: {error}"
        expected = any(reason.lower() in found.lower() for reason in reasons)
        assert expected, f"refused for another reason: {found}"
    else:
        raise AssertionError("this should have been refused")


def wait_until(check: Callable, seconds: float = 30) -> None:
    end = time.monotonic() + seconds
    while True:
        try:
            if check():
                return
        except Exception:
            if time.monotonic() > end:
                raise
        assert time.monotonic() < end, "timed out"
        time.sleep(0.1)


def free_port() -> int:
    with socket.socket() as new:
        new.bind(("127.0.0.1", 0))
        return new.getsockname()[1]


def download(url: str, sha256: str) -> Path:
    """Fetches a released file into a new folder and refuses it if its contents changed."""
    path = Path(tempfile.mkdtemp()) / url.rsplit("/", 1)[1]
    # Some servers refuse Python's own name for itself.
    request = urllib.request.Request(url, headers={"User-Agent": "probe"})
    with urllib.request.urlopen(request, timeout=300) as reply:
        content = reply.read()
    found = hashlib.sha256(content).hexdigest()
    assert found == sha256, f"{url} has changed: {found}"
    path.write_bytes(content)
    path.chmod(0o755)
    return path


@contextmanager
def container(
    image: str, port: int, *options: str, command: tuple[str, ...] = ()
) -> Iterator[tuple[str, int]]:
    """A throwaway container. Gives its id and the local port that reaches `port`."""
    publish = ["-p", f"127.0.0.1::{port}", "--memory", "2g"]
    command = ["docker", "run", "-d", "--rm", *publish, *options, image, *command]
    name = subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()
    try:
        ports = ["docker", "port", name, str(port)]
        address = subprocess.run(ports, check=True, capture_output=True, text=True).stdout
        yield name, int(address.split()[0].rsplit(":", 1)[1])
    finally:
        subprocess.run(["docker", "stop", "-t", "1", name], capture_output=True)


def main(system: str, version: str) -> None:
    """Runs all probes, or only those named on the command line."""
    chosen = {name: PROBES[name] for name in sys.argv[1:] or PROBES}
    failed = 0
    for name, function in chosen.items():
        try:
            function()
            print(f"ok      {name}")
        except Exception:
            failed += 1
            print(f"FAILED  {name}\n{traceback.format_exc()}")
    print(f"{system} {version}: {len(chosen) - failed} of {len(chosen)} probes passed")
    sys.exit(failed > 0)
