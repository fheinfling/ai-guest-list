"""Socket tests must skip when the sandbox permits bind but denies connect."""
import socket

import pytest

from tests import test_codexhome as homes


@pytest.mark.parametrize("family", ["unix"])
@pytest.mark.parametrize("denied", [None, "socket", "bind", "listen", "connect", "accept"])
def test_socket_probe_checks_connections_and_closes_every_socket(monkeypatch, tmp_path, family, denied):
    calls, opened, closed = [], [], []

    class FakeSocket:
        def __init__(self, *_args):
            self.step("socket")
            opened.append(self)
        def step(self, operation):
            calls.append(operation)
            if operation == denied:
                raise PermissionError("sandbox denies operation")
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            self.close()
        def close(self):
            closed.append(self)
        def settimeout(self, value):
            assert value > 0
        def bind(self, address):
            self.step("bind")
        def listen(self, backlog):
            self.step("listen")
        def connect(self, address):
            self.step("connect")
        def getsockname(self):
            return ("127.0.0.1", 12345)
        def accept(self):
            self.step("accept")
            return FakeSocket(), None

    monkeypatch.setattr(socket, "socket", FakeSocket)
    if denied:
        with pytest.raises(pytest.skip.Exception):
            homes._require_unix_connections(tmp_path / "probe")
    else:
        homes._require_unix_connections(tmp_path / "probe")
    if denied is None:
        assert calls == ["socket", "socket", "bind", "listen", "connect", "accept", "socket"]
    else:
        assert calls[-1] == denied
    assert set(closed) == set(opened)
    assert len(closed) == len(opened)


def test_short_home_checks_unix_connections(monkeypatch):
    class ProbeCalled(Exception):
        pass
    def probe(target):
        assert target.name == "probe"
        raise ProbeCalled
    monkeypatch.setattr(homes, "_require_unix_connections", probe)
    fixture = homes.short_home.__wrapped__(monkeypatch)
    try:
        with pytest.raises(ProbeCalled):
            next(fixture)
    finally:
        fixture.close()
