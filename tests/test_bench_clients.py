from contextlib import contextmanager

import pytest

from bench import clients
from bench.system import Client, System, Unsupported

ROW = {"id": 0, "name": "Person 0", "age": 20, "city": "City 00", "friend": 1, "since": 2000}


class Reader(Client):
    """Finds everybody, and cannot write."""

    def lookup(self, id):
        return ["Person 1", 30, "City 00"]

    def write_one(self, row):
        raise Unsupported("It has no transactions.")

    totals = within = by_city = distance = write_many = None


class Embedded(System):
    kind = "embedded"

    @contextmanager
    def running(self, folder, synced):
        yield

    def connect(self):
        return Reader()

    load = disk = None


Reader.__abstractmethods__ = Embedded.__abstractmethods__ = frozenset()


@pytest.fixture(autouse=True)
def hurry(monkeypatch):
    monkeypatch.setattr(clients, "WARM_UP", 0.05)
    monkeypatch.setattr(clients, "MEASURED", 0.1)


def test_what_a_client_cannot_do_is_not_an_error():
    with pytest.raises(Unsupported, match="no transactions"):
        clients.crowd(Embedded(), [["write_single", {"row": ROW}, None]], 4, 3, lambda: None)


def test_all_clients_are_counted():
    requests = [["lookup", {"id": 1}, ["Person 1", 30, "City 00"]]]
    found = clients.crowd(Embedded(), requests, 4, 3, lambda: None)
    assert found["clients"] == 4 and found["rate"] > 0 and found["added"] == [0, 0, 0, 0]
