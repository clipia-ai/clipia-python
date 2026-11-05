"""Retry backoff: jitter with a floor inside the exponential window, Retry-After wins."""

from __future__ import annotations

import httpx
import pytest
import respx

from clipia import Clipia, ClipiaApiError
from clipia import _client
from clipia._client import MAX_POLL_BACKOFF, _poll_backoff

BASE_URL = "https://api.clipia.ai"
RID = "764cabcf-b745-4b3e-ae38-1200304cf45b"


def _transient() -> ClipiaApiError:
    return ClipiaApiError(status=503, code="service_unavailable", type="api_error", message="x")


def test_backoff_spreads_over_the_upper_half_of_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_client.random, "random", lambda: 1.0)
    assert _poll_backoff(_transient(), 0, 0.5) == 0.5
    assert _poll_backoff(_transient(), 1, 0.5) == 1.0
    assert _poll_backoff(_transient(), 3, 0.5) == 4.0

    # The floor: half of the window, never an immediate retry.
    monkeypatch.setattr(_client.random, "random", lambda: 0.0)
    assert _poll_backoff(_transient(), 3, 0.5) == 2.0

    monkeypatch.setattr(_client.random, "random", lambda: 0.5)
    assert _poll_backoff(_transient(), 2, 1.0) == 3.0


def test_backoff_never_exceeds_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_client.random, "random", lambda: 1.0)
    assert _poll_backoff(_transient(), 20, 1.0) == MAX_POLL_BACKOFF
    monkeypatch.setattr(_client.random, "random", lambda: 0.0)
    assert _poll_backoff(_transient(), 20, 1.0) == MAX_POLL_BACKOFF / 2


def test_backoff_is_zero_for_zero_base() -> None:
    # retry_delay=0.0 keeps retries immediate (the test suites rely on it).
    assert _poll_backoff(_transient(), 5, 0.0) == 0.0


def test_backoff_stays_inside_the_window_with_real_random() -> None:
    for _ in range(100):
        wait = _poll_backoff(_transient(), 2, 0.5)
        assert 1.0 <= wait <= 2.0


def test_retry_after_wins_over_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_client.random, "random", lambda: 1.0)
    exc = ClipiaApiError(status=429, code="rate_limit_exceeded", type="rate_limit_error", message="x", retry_after=7.0)
    assert _poll_backoff(exc, 5, 0.5) == 7.0


def test_network_error_uses_jittered_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_client.random, "random", lambda: 1.0)
    assert _poll_backoff(httpx.ConnectError("boom"), 1, 0.5) == 1.0


@respx.mock
def test_submit_sleeps_a_jittered_backoff_between_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list = []
    monkeypatch.setattr(_client.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(_client.random, "random", lambda: 0.5)
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"code": "service_unavailable", "message": "x"}}),
            httpx.Response(502, json={"error": {"code": "service_unavailable", "message": "x"}}),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    client = Clipia(api_key="clipia_live_test_key", base_url=BASE_URL, retry_delay=1.0, max_retries=2)
    job = client.submit("nano-banana-2", input={"prompt": "x"})
    assert job.request_id == RID
    # attempt 0 → window [0.5 s, 1 s], attempt 1 → window [1 s, 2 s]; random = 0.5.
    assert sleeps == [0.75, 1.5]
