"""Tests for the synchronous Clipia client (respx-mocked httpx)."""

from __future__ import annotations

import httpx
import pytest
import respx

from clipia import Clipia, ClipiaApiError, ClipiaTimeoutError

BASE_URL = "https://api.clipia.ai"
RID = "764cabcf-b745-4b3e-ae38-1200304cf45b"


def make_client() -> Clipia:
    return Clipia(api_key="clipia_live_test_key", base_url=BASE_URL)


@respx.mock
def test_submit_sends_bearer_header_and_body() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(
            200,
            json={
                "request_id": RID,
                "status": "IN_QUEUE",
                "queue_position": 2,
                "status_url": f"{BASE_URL}/v1/requests/{RID}/status",
                "response_url": f"{BASE_URL}/v1/requests/{RID}",
                "cost": 12,
            },
        )
    )
    client = make_client()
    job = client.submit("nano-banana-2", input={"prompt": "a cat"})

    assert job.request_id == RID
    assert job.status == "IN_QUEUE"
    assert job.queue_position == 2
    assert job.cost == 12

    request = route.calls.last.request
    # Auth header uses the "Bearer <token>" scheme.
    assert request.headers["authorization"] == "Bearer clipia_live_test_key"
    # Body wraps params under "input".
    import json

    assert json.loads(request.content) == {"input": {"prompt": "a cat"}}


@respx.mock
def test_submit_auto_generates_idempotency_key() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    client = make_client()
    client.submit("nano-banana-2", input={"prompt": "x"})

    request = respx.calls.last.request
    key = request.headers.get("idempotency-key")
    assert key is not None
    # Looks like a UUID v4.
    import uuid

    parsed = uuid.UUID(key)
    assert parsed.version == 4


@respx.mock
def test_submit_explicit_idempotency_key_and_webhook() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    client = make_client()
    client.submit(
        "nano-banana-2",
        input={"prompt": "x"},
        webhook_url="https://hook.example.com/clipia",
        idempotency_key="fixed-key-123",
    )

    request = respx.calls.last.request
    assert request.headers["idempotency-key"] == "fixed-key-123"
    import json

    body = json.loads(request.content)
    assert body["webhook_url"] == "https://hook.example.com/clipia"


@respx.mock
def test_submit_max_credits_and_cost_exceeds_limit() -> None:
    """#5943: max_credits goes in the body; 402 cost_exceeds_limit is not retried."""
    route = respx.post(f"{BASE_URL}/v1/models/seedance-2-fast-t2v").mock(
        return_value=httpx.Response(
            402,
            json={
                "error": {
                    "type": "billing_error",
                    "code": "cost_exceeds_limit",
                    "message": "The estimated cost is 30 credits, above max_credits 10.",
                    "cost": 30,
                    "max_credits": 10,
                }
            },
        )
    )
    client = make_client()
    with pytest.raises(ClipiaApiError) as exc:
        client.submit("seedance-2-fast-t2v", input={"prompt": "x"}, max_credits=10)
    import json

    assert json.loads(route.calls.last.request.content) == {
        "input": {"prompt": "x"},
        "max_credits": 10,
    }
    assert route.call_count == 1
    assert exc.value.status == 402
    assert exc.value.code == "cost_exceeds_limit"
    assert exc.value.body["error"]["cost"] == 30


@respx.mock
def test_status() -> None:
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(
            200,
            json={
                "request_id": RID,
                "status": "IN_PROGRESS",
                "queue_position": None,
                "progress": 45,
                "logs": [],
            },
        )
    )
    client = make_client()
    status = client.status(RID)
    assert status.status == "IN_PROGRESS"
    assert status.progress == 45
    assert status.is_terminal is False


@respx.mock
def test_result_completed() -> None:
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            200,
            json={
                "request_id": RID,
                "status": "COMPLETED",
                "model": "nano-banana-2",
                "output": {"images": [{"url": "https://media.clipia.ai/works/x.png"}]},
                "cost": 12,
            },
        )
    )
    client = make_client()
    result = client.result(RID)
    assert result.status == "COMPLETED"
    assert result.pending is False
    assert result.is_terminal is True
    assert result.output["images"][0]["url"].endswith("x.png")


@respx.mock
def test_result_pending_returns_202_flag() -> None:
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            202, json={"request_id": RID, "status": "IN_PROGRESS"}
        )
    )
    client = make_client()
    result = client.result(RID)
    assert result.pending is True
    assert result.status == "IN_PROGRESS"
    # 202 must not raise.
    assert result.warnings == []


@respx.mock
def test_status_and_result_expose_audio_dropped() -> None:
    warning = {
        "code": "audio_dropped",
        "parameter": "generate_audio",
        "message": "The video is generated without sound.",
    }
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(
            200,
            json={"request_id": RID, "status": "IN_PROGRESS", "warnings": [warning]},
        )
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            200,
            json={
                "request_id": RID,
                "status": "COMPLETED",
                "model": "seedance-2-fast-t2v",
                "output": {"video": {"url": "https://media.clipia.ai/works/x.mp4"}},
                "cost": 40,
                "warnings": [warning],
            },
        )
    )
    client = make_client()

    status = client.status(RID)
    assert [(w.code, w.parameter) for w in status.warnings] == [
        ("audio_dropped", "generate_audio")
    ]

    result = client.result(RID)
    assert [(w.code, w.parameter) for w in result.warnings] == [
        ("audio_dropped", "generate_audio")
    ]
    assert result.warnings[0].message == warning["message"]


@respx.mock
def test_estimate() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2/estimate").mock(
        return_value=httpx.Response(200, json={"credits": 12})
    )
    client = make_client()
    est = client.models.estimate("nano-banana-2", {"prompt": "x", "aspect_ratio": "16:9"})
    assert est.credits == 12

    import json

    assert json.loads(route.calls.last.request.content) == {
        "input": {"prompt": "x", "aspect_ratio": "16:9"}
    }


@respx.mock
def test_submit_and_estimate_expose_ignored_parameters() -> None:
    warning = {
        "code": "unsupported_parameter",
        "parameter": "duration",
        "message": 'Parameter "duration" is not supported by model "nano-banana-2" and was ignored.',
    }
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(
            200,
            json={
                "request_id": RID,
                "status": "IN_QUEUE",
                "status_url": f"{BASE_URL}/v1/requests/{RID}/status",
                "response_url": f"{BASE_URL}/v1/requests/{RID}",
                "cost": 12,
                "warnings": [warning],
            },
        )
    )
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2/estimate").mock(
        return_value=httpx.Response(200, json={"credits": 12, "warnings": [warning]})
    )
    client = make_client()

    job = client.submit("nano-banana-2", input={"prompt": "a cat"})
    assert [(w.code, w.parameter) for w in job.warnings] == [
        ("unsupported_parameter", "duration")
    ]
    assert job.warnings[0].message == warning["message"]

    est = client.models.estimate("nano-banana-2", {"prompt": "a cat"})
    assert est.credits == 12
    assert [w.parameter for w in est.warnings] == ["duration"]


@respx.mock
def test_responses_without_warnings_give_an_empty_list() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(
            200,
            json={
                "request_id": RID,
                "status": "IN_QUEUE",
                "status_url": f"{BASE_URL}/v1/requests/{RID}/status",
                "response_url": f"{BASE_URL}/v1/requests/{RID}",
            },
        )
    )
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2/estimate").mock(
        return_value=httpx.Response(200, json={"credits": 12})
    )
    client = make_client()

    assert client.submit("nano-banana-2", input={"prompt": "a cat"}).warnings == []
    assert client.models.estimate("nano-banana-2", {"prompt": "a cat"}).warnings == []


@respx.mock
def test_models_list_and_get() -> None:
    respx.get(f"{BASE_URL}/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"slug": "nano-banana-2"}]})
    )
    respx.get(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"slug": "nano-banana-2", "type": "image"})
    )
    client = make_client()
    listing = client.models.list()
    assert listing["data"][0]["slug"] == "nano-banana-2"
    detail = client.models.get("nano-banana-2")
    assert detail["type"] == "image"


@respx.mock
def test_models_list_accepts_openai_compatible_llm_entries() -> None:
    respx.get(f"{BASE_URL}/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {
                        "id": "gpt-5.6-sol",
                        "canonical_slug": "openai/gpt-5.6-sol",
                        "object": "model",
                        "name": "GPT-5.6 Sol",
                        "context_length": 400000,
                        "pricing": {
                            "prompt": "0.00000499875",
                            "completion": "0.00003",
                        },
                    }
                ],
            },
        )
    )
    client = make_client()
    listing = client.models.list()
    assert listing["object"] == "list"
    assert listing["data"][0]["id"] == "gpt-5.6-sol"
    assert listing["data"][0]["pricing"]["completion"] == "0.00003"


@respx.mock
def test_account_get() -> None:
    respx.get(f"{BASE_URL}/v1/account").mock(
        return_value=httpx.Response(200, json={"balance": {"credits": 1840}})
    )
    client = make_client()
    acct = client.account.get()
    assert acct["balance"]["credits"] == 1840


@respx.mock
def test_subscribe_polls_until_completed() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    # status: IN_QUEUE -> IN_PROGRESS -> COMPLETED
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        side_effect=[
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
            httpx.Response(200, json={"request_id": RID, "status": "IN_PROGRESS", "progress": 50}),
            httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"}),
        ]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            200,
            json={"request_id": RID, "status": "COMPLETED", "output": {"images": []}},
        )
    )

    updates = []
    client = make_client()
    result = client.subscribe(
        "nano-banana-2",
        input={"prompt": "x"},
        on_queue_update=updates.append,
        poll_interval=0.0,
        timeout=10.0,
    )
    assert result.status == "COMPLETED"
    assert [u.status for u in updates] == ["IN_QUEUE", "IN_PROGRESS", "COMPLETED"]


@respx.mock
def test_subscribe_stops_on_canceled() -> None:
    # Регрессия: CANCELED — терминальный, subscribe не должен зависнуть.
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        side_effect=[
            httpx.Response(200, json={"request_id": RID, "status": "IN_PROGRESS"}),
            httpx.Response(200, json={"request_id": RID, "status": "CANCELED"}),
        ]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "CANCELED"})
    )

    client = make_client()
    result = client.subscribe(
        "nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=5.0
    )
    assert result.status == "CANCELED"


@respx.mock
def test_subscribe_retries_transient_503_during_poll() -> None:
    # A single 503 mid-poll must be retried, not surface as a failure.
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"code": "service_unavailable"}}),
            httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"}),
        ]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            200, json={"request_id": RID, "status": "COMPLETED", "output": {"ok": True}}
        )
    )
    client = make_client()
    result = client.subscribe(
        "nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=10.0
    )
    assert result.status == "COMPLETED"


@respx.mock
def test_subscribe_gives_up_after_max_poll_retries() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(500, json={"error": {"code": "internal_error"}})
    )
    client = make_client()
    with pytest.raises(ClipiaApiError) as exc:
        client.subscribe(
            "nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=10.0
        )
    assert exc.value.status == 500


@respx.mock
def test_subscribe_does_not_retry_non_transient_error() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    route = respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(404, json={"error": {"code": "not_found"}})
    )
    client = make_client()
    with pytest.raises(ClipiaApiError) as exc:
        client.subscribe(
            "nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=10.0
        )
    assert exc.value.status == 404
    # Polled exactly once — a 404 is not retried.
    assert route.call_count == 1


@respx.mock
def test_subscribe_honors_retry_after_header_seconds() -> None:
    # Retry-After is parsed onto the error so subscribe can pace its retry.
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        side_effect=[
            httpx.Response(
                429,
                json={"error": {"code": "rate_limited"}},
                headers={"Retry-After": "0"},
            ),
            httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"}),
        ]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})
    )
    client = make_client()
    result = client.subscribe(
        "nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=10.0
    )
    assert result.status == "COMPLETED"


@respx.mock
def test_subscribe_times_out() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_PROGRESS"})
    )
    client = make_client()
    with pytest.raises(ClipiaTimeoutError) as exc:
        client.subscribe(
            "nano-banana-2",
            input={"prompt": "x"},
            poll_interval=0.0,
            timeout=0.0,
        )
    assert exc.value.request_id == RID
    assert exc.value.code == "poll_timeout"


@respx.mock
def test_error_401_raises_clipia_api_error() -> None:
    respx.get(f"{BASE_URL}/v1/account").mock(
        return_value=httpx.Response(
            401,
            json={
                "error": {
                    "type": "invalid_request_error",
                    "code": "invalid_api_key",
                    "message": "Key revoked",
                }
            },
        )
    )
    client = make_client()
    with pytest.raises(ClipiaApiError) as exc:
        client.account.get()
    assert exc.value.status == 401
    assert exc.value.code == "invalid_api_key"
    assert exc.value.message == "Key revoked"
    assert exc.value.type == "invalid_request_error"


@respx.mock
def test_error_402_insufficient_credits_on_submit() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(
            402,
            json={"error": {"code": "insufficient_credits", "message": "no credits"}},
        )
    )
    client = make_client()
    with pytest.raises(ClipiaApiError) as exc:
        client.submit("nano-banana-2", input={"prompt": "x"})
    assert exc.value.status == 402
    assert exc.value.code == "insufficient_credits"


def test_requires_api_key() -> None:
    with pytest.raises(ValueError):
        Clipia(api_key="")


def test_api_key_not_exposed_as_public_attr() -> None:
    client = make_client()
    # Key is stored as a protected attribute, never a public one.
    assert not hasattr(client, "api_key")
    assert client._api_key == "clipia_live_test_key"
    # repr/str never reveal the key (the surfaces that auto-print in logs/debug).
    assert "clipia_live_test_key" not in repr(client)
    assert "clipia_live_test_key" not in str(client)
    assert "base_url" in repr(client)
    # The key only lives under the protected name, not a public one.
    public_attrs = {k: v for k, v in vars(client).items() if not k.startswith("_")}
    assert "clipia_live_test_key" not in str(public_attrs)


@respx.mock
def test_slug_is_url_encoded() -> None:
    # A slug with reserved characters must be percent-encoded in the path,
    # not concatenated raw (which could alter the request target).
    encoded = "weird%2Fslug%20x"
    route = respx.get(f"{BASE_URL}/v1/models/{encoded}").mock(
        return_value=httpx.Response(200, json={"slug": "weird/slug x", "type": "image"})
    )
    client = make_client()
    detail = client.models.get("weird/slug x")
    assert detail["type"] == "image"
    assert route.called
    assert encoded in str(route.calls.last.request.url)


@respx.mock
def test_context_manager_closes() -> None:
    respx.get(f"{BASE_URL}/v1/account").mock(
        return_value=httpx.Response(200, json={"balance": {"credits": 1}})
    )
    with make_client() as client:
        client.account.get()
    # After exit, the underlying httpx client is closed.
    assert client._http.is_closed


# --- submit retries: one Idempotency-Key per call -----------------------------


def make_retry_client(**kwargs) -> Clipia:
    kwargs.setdefault("retry_delay", 0.0)
    return Clipia(api_key="clipia_live_test_key", base_url=BASE_URL, **kwargs)


@respx.mock
def test_submit_retries_503_with_same_auto_key() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"code": "service_unavailable", "message": "x"}}),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    job = make_retry_client().submit("nano-banana-2", input={"prompt": "x"})
    assert job.request_id == RID
    assert route.call_count == 2
    keys = {c.request.headers["idempotency-key"] for c in route.calls}
    assert len(keys) == 1


@respx.mock
def test_submit_retries_network_error_keeping_explicit_key() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        side_effect=[
            httpx.ConnectError("boom"),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    make_retry_client().submit("nano-banana-2", input={"prompt": "x"}, idempotency_key="order-42")
    assert [c.request.headers["idempotency-key"] for c in route.calls] == ["order-42", "order-42"]


@respx.mock
def test_submit_honors_retry_after_on_concurrency_limit() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        side_effect=[
            httpx.Response(
                429,
                json={"error": {"type": "rate_limit_error", "code": "concurrency_limit_exceeded", "message": "x"}},
                headers={"Retry-After": "0"},
            ),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    # retry_delay would be 100 s without Retry-After: the test finishing proves the header won.
    job = make_retry_client(retry_delay=100.0).submit("nano-banana-2", input={"prompt": "x"})
    assert job.request_id == RID
    assert route.call_count == 2


@respx.mock
def test_submit_gives_up_after_max_retries() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(502, json={"error": {"code": "bad_gateway", "message": "x"}})
    )
    with pytest.raises(ClipiaApiError) as exc:
        make_retry_client().submit("nano-banana-2", input={"prompt": "x"})
    assert exc.value.status == 502
    assert route.call_count == 3  # 1 try + 2 retries (default)


@respx.mock
def test_submit_does_not_retry_billing_error_and_max_retries_zero() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(
            402, json={"error": {"type": "billing_error", "code": "insufficient_credits", "message": "x"}}
        )
    )
    with pytest.raises(ClipiaApiError) as exc:
        make_retry_client().submit("nano-banana-2", input={"prompt": "x"})
    assert exc.value.code == "insufficient_credits"
    assert route.call_count == 1

    route.reset()
    route.return_value = httpx.Response(503, json={"error": {"code": "service_unavailable", "message": "x"}})
    with pytest.raises(ClipiaApiError):
        make_retry_client(max_retries=0).submit("nano-banana-2", input={"prompt": "x"})
    assert route.call_count == 1


@respx.mock
def test_subscribe_survives_transient_submit_and_returns_audio() -> None:
    respx.post(f"{BASE_URL}/v1/models/gemini-3-1-flash-tts").mock(
        side_effect=[
            httpx.ConnectError("boom"),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            200,
            json={
                "request_id": RID,
                "status": "COMPLETED",
                "output": {"audio": {"url": "https://media.clipia.ai/a.mp3", "format": "mp3"}},
            },
        )
    )
    result = make_retry_client().subscribe(
        "gemini-3-1-flash-tts", input={"prompt": "hello", "voice": "Zephyr"}, poll_interval=0.0
    )
    assert result.output["audio"]["url"].endswith(".mp3")
    assert result.output["audio"]["format"] == "mp3"


@pytest.mark.parametrize(
    "kwargs",
    [{"max_retries": -1}, {"max_retries": 1.5}, {"max_retries": True}, {"retry_delay": -0.1}],
)
def test_invalid_retry_config_raises(kwargs) -> None:
    with pytest.raises(ValueError):
        Clipia(api_key="k", base_url=BASE_URL, **kwargs)


# --- 409 request_in_progress: the first attempt is still being processed ------


def _in_progress() -> httpx.Response:
    return httpx.Response(
        409,
        json={"error": {"type": "idempotency_error", "code": "request_in_progress", "message": "x"}},
    )


@respx.mock
def test_submit_waits_out_request_in_progress_with_the_same_key() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        side_effect=[
            _in_progress(),
            _in_progress(),
            _in_progress(),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    # More attempts than max_retries: this wait has its own budget.
    job = make_retry_client(max_retries=1).submit("nano-banana-2", input={"prompt": "x"})
    assert job.request_id == RID
    assert route.call_count == 4
    assert len({c.request.headers["idempotency-key"] for c in route.calls}) == 1


@respx.mock
def test_submit_timeout_followed_by_in_progress_resolves_to_the_first_request() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        side_effect=[
            httpx.ReadTimeout("slow"),
            _in_progress(),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    job = make_retry_client().submit("nano-banana-2", input={"prompt": "x"})
    assert job.request_id == RID
    assert route.call_count == 3


@respx.mock
def test_submit_gives_up_on_in_progress_and_exposes_the_key() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_in_progress())
    with pytest.raises(ClipiaApiError) as exc:
        make_retry_client().submit("nano-banana-2", input={"prompt": "x"})
    assert exc.value.code == "request_in_progress"
    assert exc.value.idempotency_key == route.calls[0].request.headers["idempotency-key"]
    # One attempt plus MAX_IN_PROGRESS_RETRIES.
    assert route.call_count == 21


@respx.mock
def test_max_retries_zero_disables_the_in_progress_wait() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_in_progress())
    with pytest.raises(ClipiaApiError) as exc:
        make_retry_client(max_retries=0).submit(
            "nano-banana-2", input={"prompt": "x"}, idempotency_key="order-42"
        )
    assert exc.value.idempotency_key == "order-42"
    assert route.call_count == 1


@respx.mock
def test_any_error_from_submit_carries_the_key() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(402, json={"error": {"code": "subscription_required", "message": "x"}})
    )
    with pytest.raises(ClipiaApiError) as exc:
        make_retry_client().submit("nano-banana-2", input={"prompt": "x"}, idempotency_key="order-7")
    assert exc.value.idempotency_key == "order-7"


@respx.mock
def test_transport_error_from_submit_carries_the_key() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(httpx.ConnectError) as exc:
        make_retry_client().submit("nano-banana-2", input={"prompt": "x"}, idempotency_key="order-8")
    assert exc.value.idempotency_key == "order-8"


# --- subscribe: the final read, request_id on errors, pacing, the deadline ----


def _queued() -> httpx.Response:
    return httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})


def _completed() -> httpx.Response:
    return httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})


@respx.mock
def test_subscribe_retries_a_transient_failure_of_the_final_result_read() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(return_value=_completed())
    result_route = respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"code": "service_unavailable", "message": "x"}}),
            _completed(),
        ]
    )
    out = make_client().subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0)
    assert out.status == "COMPLETED"
    assert result_route.call_count == 2


@respx.mock
def test_subscribe_errors_carry_the_request_id() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    status_route = respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(return_value=_completed())
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(500, json={"error": {"code": "internal_error", "message": "x"}})
    )
    with pytest.raises(ClipiaApiError) as exc:
        make_client().subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0)
    assert exc.value.status == 500
    assert exc.value.request_id == RID

    status_route.mock(
        return_value=httpx.Response(402, json={"error": {"code": "insufficient_quota", "message": "x"}})
    )
    with pytest.raises(ClipiaApiError) as exc:
        make_client().subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0)
    assert exc.value.status == 402
    assert exc.value.request_id == RID


@respx.mock
def test_subscribe_429_with_retry_after_does_not_use_up_the_retries() -> None:
    paced = httpx.Response(
        429, json={"error": {"code": "rate_limit_exceeded"}}, headers={"Retry-After": "0"}
    )
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    # More in a row than MAX_POLL_RETRIES (4).
    status_route = respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        side_effect=[paced] * 8 + [_completed()]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(return_value=_completed())
    out = make_client().subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=30.0)
    assert out.status == "COMPLETED"
    assert status_route.call_count == 9


@respx.mock
def test_subscribe_429_without_retry_after_still_counts_as_a_failure() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    status_route = respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}})
    )
    with pytest.raises(ClipiaApiError) as exc:
        make_client().subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=30.0)
    assert exc.value.request_id == RID
    assert status_route.call_count == 5


@respx.mock
def test_subscribe_deadline_bounds_a_pause_the_server_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    from clipia import _client

    sleeps: list = []
    real_sleep = _client.time.sleep

    def record(seconds: float) -> None:
        sleeps.append(seconds)
        real_sleep(seconds)

    monkeypatch.setattr(_client.time, "sleep", record)
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(
            429, json={"error": {"code": "rate_limit_exceeded"}}, headers={"Retry-After": "30"}
        )
    )
    with pytest.raises(ClipiaTimeoutError) as exc:
        make_client().subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=0.05)
    assert exc.value.request_id == RID
    assert sleeps and all(seconds <= 0.05 for seconds in sleeps)


@respx.mock
def test_subscribe_deadline_bounds_the_pause_between_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    from clipia import _client

    sleeps: list = []
    real_sleep = _client.time.sleep

    def record(seconds: float) -> None:
        sleeps.append(seconds)
        real_sleep(seconds)

    monkeypatch.setattr(_client.time, "sleep", record)
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_PROGRESS"})
    )
    with pytest.raises(ClipiaTimeoutError):
        make_client().subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=30.0, timeout=0.05)
    assert sleeps and all(seconds <= 0.05 for seconds in sleeps)


LIST_PAGE = {
    "object": "list",
    "data": [
        {
            "request_id": RID,
            "status": "COMPLETED",
            "media_kind": "image",
            "model": "nano-banana-2",
            "prompt": "A red fox in fresh snow",
            "preview_url": "https://media.clipia.ai/works/x.webp",
            "output": {"images": [{"url": "https://media.clipia.ai/works/x.webp"}]},
            "cost": 2,
            "created_at": "2026-06-01T12:00:00.000Z",
            "completed_at": "2026-06-01T12:00:18.000Z",
        },
        {
            "request_id": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
            "status": "IN_PROGRESS",
            "media_kind": "video",
            "model": "seedance-2-fast-i2v",
            "prompt": "The fox runs",
            "preview_url": None,
            "output": {},
            "cost": 23,
            "created_at": "2026-06-01T11:59:00.000Z",
            "completed_at": None,
            "stage": "processing",
        },
    ],
    "has_more": True,
    "next_cursor": "abc_-1",
}


@respx.mock
def test_list_requests_without_filters() -> None:
    route = respx.get(f"{BASE_URL}/v1/requests").mock(
        return_value=httpx.Response(200, json=LIST_PAGE)
    )
    page = make_client().list_requests()

    assert route.calls.last.request.url.query == b""
    assert page.has_more is True
    assert page.next_cursor == "abc_-1"
    assert [item.request_id for item in page.items] == [
        RID,
        "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
    ]
    first, second = page.items
    assert first.is_terminal is True
    assert first.preview_url.endswith("x.webp")
    assert first.output["images"][0]["url"].endswith("x.webp")
    assert second.stage == "processing"
    assert second.preview_url is None
    assert second.is_terminal is False


@respx.mock
def test_list_requests_passes_filters_as_query() -> None:
    route = respx.get(f"{BASE_URL}/v1/requests").mock(
        return_value=httpx.Response(
            200, json={"object": "list", "data": [], "has_more": False, "next_cursor": None}
        )
    )
    page = make_client().list_requests(
        type="video", status="COMPLETED", limit=5, cursor="prev_cursor-1"
    )

    params = dict(route.calls.last.request.url.params)
    assert params == {
        "type": "video",
        "status": "COMPLETED",
        "limit": "5",
        "cursor": "prev_cursor-1",
    }
    assert page.items == []
    assert page.has_more is False
    assert page.next_cursor is None


@respx.mock
def test_list_requests_surfaces_insufficient_scope() -> None:
    respx.get(f"{BASE_URL}/v1/requests").mock(
        return_value=httpx.Response(
            403,
            json={
                "error": {
                    "type": "permission_error",
                    "code": "insufficient_scope",
                    "message": "scope read",
                }
            },
        )
    )
    with pytest.raises(ClipiaApiError) as excinfo:
        make_client().list_requests()
    assert excinfo.value.status == 403
    assert excinfo.value.code == "insufficient_scope"


# -- avatars (#6655) ------------------------------------------------------------

AVATAR = "3f0c9a52-7d1e-4b8a-9c2f-5e6d7a8b9c01"


@respx.mock
def test_avatars_create_sends_an_idempotency_key_estimate_does_not() -> None:
    import json

    created = respx.post(f"{BASE_URL}/v1/avatars").mock(
        return_value=httpx.Response(200, json={"avatar_id": AVATAR, "cost_credits": 20})
    )
    estimate = respx.post(f"{BASE_URL}/v1/avatars/estimate").mock(
        return_value=httpx.Response(200, json={"credits": 45})
    )
    client = make_client()
    body = {"name": "Mira", "description": "A red-haired woman of about 30"}

    assert client.avatars.create(body)["avatar_id"] == AVATAR
    request = created.calls.last.request
    assert json.loads(request.content) == body
    assert len(request.headers["idempotency-key"]) == 36

    assert client.avatars.estimate(body)["credits"] == 45
    assert "idempotency-key" not in estimate.calls.last.request.headers


@respx.mock
def test_avatars_max_credits_goes_in_the_body() -> None:
    import json

    created = respx.post(f"{BASE_URL}/v1/avatars").mock(
        return_value=httpx.Response(200, json={"avatar_id": AVATAR, "cost_credits": 20})
    )
    works = respx.post(f"{BASE_URL}/v1/avatars/{AVATAR}/generate").mock(
        return_value=httpx.Response(200, json={"status": "started", "request_ids": []})
    )
    client = make_client()
    body = {"name": "Mira", "description": "A red-haired woman of about 30"}

    client.avatars.create(body, max_credits=50)
    assert json.loads(created.calls.last.request.content) == {**body, "max_credits": 50}
    assert body == {"name": "Mira", "description": "A red-haired woman of about 30"}

    client.avatars.generate(AVATAR, {"kind": "photo"}, max_credits=12)
    assert json.loads(works.calls.last.request.content) == {"kind": "photo", "max_credits": 12}


@respx.mock
def test_avatars_get_update_delete() -> None:
    card = respx.get(f"{BASE_URL}/v1/avatars/{AVATAR}").mock(
        return_value=httpx.Response(200, json={"avatar_id": AVATAR, "assets": []})
    )
    patch = respx.patch(f"{BASE_URL}/v1/avatars/{AVATAR}").mock(
        return_value=httpx.Response(200, json={"action": "rename", "avatar": {}})
    )
    delete = respx.delete(f"{BASE_URL}/v1/avatars/{AVATAR}").mock(
        return_value=httpx.Response(200, json={"action": "delete", "deleted": True})
    )
    client = make_client()

    client.avatars.get(AVATAR, wait_seconds=20, include_options=True)
    assert dict(card.calls.last.request.url.params) == {
        "wait_seconds": "20",
        "include_options": "true",
    }
    client.avatars.update(AVATAR, {"name": "Anna Smith"})
    assert patch.called

    with pytest.raises(ValueError):
        client.avatars.delete(AVATAR, confirm_name="")
    client.avatars.delete(AVATAR, confirm_name="Anna Smith", delete_photos=False)
    assert dict(delete.calls.last.request.url.params) == {
        "confirm_name": "Anna Smith",
        "delete_photos": "false",
    }


@respx.mock
def test_avatars_generate_keeps_the_key_on_the_error() -> None:
    respx.post(f"{BASE_URL}/v1/avatars/{AVATAR}/generate").mock(
        return_value=httpx.Response(
            402,
            json={
                "error": {
                    "type": "billing_error",
                    "code": "insufficient_credits",
                    "message": "Top up",
                }
            },
        )
    )
    client = make_client()
    with pytest.raises(ClipiaApiError) as raised:
        client.avatars.generate(AVATAR, {"kind": "portrait"}, idempotency_key="k-1")
    assert raised.value.idempotency_key == "k-1"  # type: ignore[attr-defined]
    assert respx.calls.last.request.headers["idempotency-key"] == "k-1"


@respx.mock
def test_avatars_wardrobe_and_generate_estimate() -> None:
    respx.post(f"{BASE_URL}/v1/avatars/{AVATAR}/generate/estimate").mock(
        return_value=httpx.Response(200, json={"kind": "talking", "credits": None})
    )
    added = respx.post(f"{BASE_URL}/v1/avatars/wardrobe").mock(
        return_value=httpx.Response(200, json={"action": "add_wardrobe_item"})
    )
    removed = respx.delete(f"{BASE_URL}/v1/avatars/wardrobe/item-1").mock(
        return_value=httpx.Response(200, json={"action": "remove_wardrobe_item"})
    )
    client = make_client()
    assert client.avatars.estimate_generate(AVATAR, {"kind": "talking"})["credits"] is None
    client.avatars.add_wardrobe_item({"kind": "outfit", "image_url": "https://example.com/c.jpg"})
    client.avatars.remove_wardrobe_item("item-1")
    assert added.called and removed.called
