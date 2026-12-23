"""One dropped connection must not cost a product; a real answer is final."""

import io
import urllib.error

import pytest

from .. import io_utils

URL = "https://x.test/a"


class _Resp:
    headers = {"Content-Type": "text/plain"}

    def read(self):
        return b"ok"

    def geturl(self):
        return URL

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


@pytest.fixture
def net(monkeypatch):
    """A scripted urlopen: each call raises or returns the next outcome."""
    calls, slept = [], []
    outcomes = []

    def fake(req, timeout=None):
        calls.append(req.full_url)
        out = outcomes.pop(0) if outcomes else _Resp()
        if isinstance(out, BaseException):
            raise out
        return out

    monkeypatch.setattr(io_utils.urllib.request, "urlopen", fake)
    monkeypatch.setattr(io_utils.time, "sleep", slept.append)
    monkeypatch.setattr(io_utils, "_retry_spent", {})
    return outcomes, calls, slept


def _unreachable():
    return urllib.error.URLError(OSError(101, "Network is unreachable"))


def _http(code):
    return urllib.error.HTTPError(URL, code, "x", {}, io.BytesIO())


@pytest.mark.parametrize("make", [
    _unreachable, lambda: _http(503), lambda: _http(429),
    lambda: TimeoutError("timed out"), lambda: ConnectionResetError()])
def test_a_transient_failure_is_retried(net, make, capsys):
    outcomes, calls, _slept = net
    outcomes += [make(), make()]
    assert io_utils.http_get(URL) == b"ok"
    assert len(calls) == 3
    assert "retry 1/2" in capsys.readouterr().out     # loud (footgun 32)


@pytest.mark.parametrize("code", [403, 404])
def test_an_answer_is_not_retried(net, code):
    outcomes, calls, slept = net
    outcomes.append(_http(code))
    with pytest.raises(urllib.error.HTTPError):
        io_utils.http_get(URL)
    assert len(calls) == 1 and slept == []


def test_a_lasting_failure_still_raises(net):
    outcomes, calls, _slept = net
    outcomes += [_unreachable() for _ in range(3)]
    with pytest.raises(urllib.error.URLError):
        io_utils.http_get(URL)
    assert len(calls) == 3


def test_an_outage_cannot_spend_more_than_the_budget(net):
    outcomes, _calls, slept = net
    outcomes += [_unreachable() for _ in range(3000)]
    for _ in range(500):
        with pytest.raises(urllib.error.URLError):
            io_utils.http_get(URL)
    assert sum(slept) <= io_utils.RETRY_BUDGET_S + max(io_utils.RETRY_DELAYS_S)
