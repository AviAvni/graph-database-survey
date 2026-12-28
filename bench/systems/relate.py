# /// script
# requires-python = ">=3.12"
# dependencies = ["relate-db==1.7.0"]
# ///
"""Relate, as a library inside the program."""

import os
import platform
from contextlib import contextmanager

import relate

from bench.system import CypherClient, System, Turns, folder_size, run, with_header
from probes.common import download

BUILDS = {
    "x86_64": ("amd64", "9568b11f59f7755b77d0d4cb631d221cddedec65c47a3e3d287fa5d2dd5ca1e1"),
    "aarch64": ("arm64", "92b8f4236cc878a214eee591e9c483e9b78ca74d15d32ebbe9e27c11af8c7024"),
}
os.environ |= {"DO_NOT_TRACK": "1", "RELATE_TELEMETRY": "0"}


class Connection(CypherClient):
    def __init__(self, store: str):
        self.connection = relate.connect(store)

    def rows(self, query: str, **parameters) -> list[list]:
        found = self.connection.execute(query, parameters)
        return [list(dict(row).values()) for row in found]


class Relate(System):
    name = "Relate"
    version = "1.7.0"
    kind = "embedded"
    client = "Python library, relate-db 1.7.0"
    loader = "relate import, which also creates the index"
    defaults = "Every commit reaches the disk before it is confirmed."
    note = "The library allows one connection and one thread, so the eight clients take turns."
    sync = "default"
    synced = "Durability mode full, which is the default."

    def convert(self, people, knows, folder):
        return (
            with_header(
                people, folder / "Person.csv", "id:ID(Person),name:string,age:int,city:string"
            ),
            with_header(knows, folder / "KNOWS.csv", ":START_ID(Person),:END_ID(Person),since:int"),
        )

    @contextmanager
    def running(self, folder, synced):
        build, checksum = BUILDS[platform.machine()]
        address = f"https://github.com/relatedb/relate/releases/download/v{self.version}"
        self.program = download(f"{address}/relate-linux-{build}", checksum)
        self.folder = folder
        self.store = str(folder / "people")
        yield

    def load(self, people, knows):
        files = ["--nodes", f"Person={people}", "--relationships", f"KNOWS={knows}"]
        run(self.program, "import", "-d", self.store, *files)
        self.main = Connection(self.store)  # a store can be opened only once
        # The importer has already created an index on the id.
        indexes = self.main.rows("SHOW INDEXES YIELD labelsOrTypes, properties")
        assert [["Person"], ["id"]] in indexes, indexes

    def connect(self):
        return self.main

    @contextmanager
    def many_clients(self):
        self.main.connection.close()
        shared = Turns(lambda: Connection(self.store))
        yield lambda: shared
        shared.thread.submit(shared.client.connection.close).result()
        self.main = Connection(self.store)

    def disk(self):
        return folder_size(self.folder)


SYSTEM = Relate
