"""Tests for the asynchronous Clipia client (respx-mocked httpx)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from clipia import AsyncClipia, ClipiaApiError, ClipiaTimeoutError

BASE_URL = "https://api.clipia.ai"
RID = "764cabcf-b745-4b3e-ae38-1200304cf45b"


def make_client() -> AsyncClipia:
    return AsyncClipia(api_key="clipia_live_test_key", base_url=BASE_URL)


@respx.mock
@pytest.mark.asyncio
async def test_async_submit_sends_bearer_header() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(
            200, json={"request_id": RID, "status": "IN_QUEUE", "cost": 12}
        )
    )
    async with make_client() as client:
        job = await client.submit("nano-banana-2", input={"prompt": "a cat"})
    assert job.request_id == RID
    assert job.cost == 12
    assert (
        route.calls.last.request.headers["authorization"]
        == "Bearer clipia_live_test_key"
    )


@respx.mock
@pytest.mark.asyncio
async def test_async_submit_and_subscribe_send_max_credits() -> None:
    """#5943: the spending limit of the call reaches the body of both helpers."""
    import json

    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(
            200, json={"request_id": RID, "status": "COMPLETED", "cost": 2}
        )
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})
    )
    async with make_client() as client:
        await client.submit("nano-banana-2", input={"prompt": "x"}, max_credits=5)
        assert json.loads(route.calls.last.request.content)["max_credits"] == 5
        await client.subscribe(
            "nano-banana-2", input={"prompt": "x"}, max_credits=7, poll_interval=0
        )
        assert json.loads(route.calls.last.request.content)["max_credits"] == 7


@respx.mock
@pytest.mark.asyncio
async def test_async_status_result_estimate() -> None:
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            200, json={"request_id": RID, "status": "COMPLETED", "output": {"images": []}}
        )
    )
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2/estimate").mock(
        return_value=httpx.Response(200, json={"credits": 12})
    )
    async with make_client() as client:
        assert (await client.status(RID)).status == "COMPLETED"
        assert (await client.result(RID)).output == {"images": []}
        est = await client.models.estimate("nano-banana-2", {"prompt": "x"})
        assert est.credits == 12


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_polls_until_completed() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        side_effect=[
            httpx.Response(200, json={"request_id": RID, "status": "IN_PROGRESS"}),
            httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"}),
        ]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            200, json={"request_id": RID, "status": "COMPLETED", "output": {"ok": True}}
        )
    )
    seen = []
    async with make_client() as client:
        result = await client.subscribe(
            "nano-banana-2",
            input={"prompt": "x"},
            on_queue_update=lambda s: seen.append(s.status),
            poll_interval=0.0,
            timeout=10.0,
        )
    assert result.status == "COMPLETED"
    assert seen == ["IN_PROGRESS", "COMPLETED"]


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_async_callback() -> None:
    respx.post(f"{BASE_URL}/v1/models/m").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})
    )
    seen = []

    async def cb(status) -> None:
        seen.append(status.status)

    async with make_client() as client:
        await client.subscribe("m", input={}, on_queue_update=cb, poll_interval=0.0)
    assert seen == ["COMPLETED"]


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_retries_transient_then_completes() -> None:
    respx.post(f"{BASE_URL}/v1/models/m").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        side_effect=[
            httpx.Response(502, json={"error": {"code": "bad_gateway"}}),
            httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"}),
        ]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        return_value=httpx.Response(
            200, json={"request_id": RID, "status": "COMPLETED", "output": {"ok": True}}
        )
    )
    async with make_client() as client:
        result = await client.subscribe(
            "m", input={"prompt": "x"}, poll_interval=0.0, timeout=10.0
        )
    assert result.status == "COMPLETED"


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_does_not_retry_non_transient() -> None:
    respx.post(f"{BASE_URL}/v1/models/m").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    route = respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(403, json={"error": {"code": "forbidden"}})
    )
    async with make_client() as client:
        with pytest.raises(ClipiaApiError) as exc:
            await client.subscribe(
                "m", input={"prompt": "x"}, poll_interval=0.0, timeout=10.0
            )
    assert exc.value.status == 403
    assert route.call_count == 1


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_times_out() -> None:
    respx.post(f"{BASE_URL}/v1/models/m").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(200, json={"request_id": RID, "status": "IN_PROGRESS"})
    )
    async with make_client() as client:
        with pytest.raises(ClipiaTimeoutError):
            await client.subscribe("m", input={}, poll_interval=0.0, timeout=0.0)


@respx.mock
@pytest.mark.asyncio
async def test_async_error_401() -> None:
    respx.get(f"{BASE_URL}/v1/account").mock(
        return_value=httpx.Response(
            401, json={"error": {"code": "invalid_api_key", "message": "bad"}}
        )
    )
    async with make_client() as client:
        with pytest.raises(ClipiaApiError) as exc:
            await client.account.get()
    assert exc.value.status == 401
    assert exc.value.code == "invalid_api_key"


def test_async_api_key_not_exposed_as_public_attr() -> None:
    client = make_client()
    assert not hasattr(client, "api_key")
    assert client._api_key == "clipia_live_test_key"
    assert "clipia_live_test_key" not in repr(client)
    assert "clipia_live_test_key" not in str(client)
    public_attrs = {k: v for k, v in vars(client).items() if not k.startswith("_")}
    assert "clipia_live_test_key" not in str(public_attrs)


@respx.mock
@pytest.mark.asyncio
async def test_async_slug_is_url_encoded() -> None:
    encoded = "weird%2Fslug%20x"
    route = respx.get(f"{BASE_URL}/v1/models/{encoded}").mock(
        return_value=httpx.Response(200, json={"slug": "weird/slug x", "type": "image"})
    )
    async with make_client() as client:
        detail = await client.models.get("weird/slug x")
    assert detail["type"] == "image"
    assert route.called
    assert encoded in str(route.calls.last.request.url)


# --- submit retries: one Idempotency-Key per call -----------------------------


@respx.mock
@pytest.mark.asyncio
async def test_async_submit_retries_with_same_key_and_retry_after() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        side_effect=[
            httpx.ConnectError("boom"),
            httpx.Response(
                429,
                json={"error": {"code": "concurrency_limit_exceeded", "message": "x"}},
                headers={"Retry-After": "0"},
            ),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    async with AsyncClipia(
        api_key="k", base_url=BASE_URL, retry_delay=0.0, max_retries=2
    ) as client:
        job = await client.submit("nano-banana-2", input={"prompt": "x"}, idempotency_key="order-42")
    assert job.request_id == RID
    assert [c.request.headers["idempotency-key"] for c in route.calls] == ["order-42"] * 3


@respx.mock
@pytest.mark.asyncio
async def test_async_submit_gives_up_and_skips_non_transient() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        return_value=httpx.Response(503, json={"error": {"code": "service_unavailable", "message": "x"}})
    )
    async with AsyncClipia(api_key="k", base_url=BASE_URL, retry_delay=0.0) as client:
        with pytest.raises(ClipiaApiError):
            await client.submit("nano-banana-2", input={"prompt": "x"})
        assert route.call_count == 3

        route.reset()
        route.return_value = httpx.Response(
            402, json={"error": {"code": "subscription_required", "message": "x"}}
        )
        with pytest.raises(ClipiaApiError) as exc:
            await client.submit("nano-banana-2", input={"prompt": "x"})
        assert exc.value.code == "subscription_required"
        assert route.call_count == 1


def test_async_invalid_retry_config_raises() -> None:
    with pytest.raises(ValueError):
        AsyncClipia(api_key="k", base_url=BASE_URL, max_retries=-1)


# --- 409 request_in_progress and the subscribe retry policy -------------------


def _in_progress() -> httpx.Response:
    return httpx.Response(
        409,
        json={"error": {"type": "idempotency_error", "code": "request_in_progress", "message": "x"}},
    )


def _queued() -> httpx.Response:
    return httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"})


def _completed() -> httpx.Response:
    return httpx.Response(200, json={"request_id": RID, "status": "COMPLETED"})


@respx.mock
@pytest.mark.asyncio
async def test_async_submit_waits_out_request_in_progress() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(
        side_effect=[
            httpx.ReadTimeout("slow"),
            _in_progress(),
            _in_progress(),
            httpx.Response(200, json={"request_id": RID, "status": "IN_QUEUE"}),
        ]
    )
    async with AsyncClipia(api_key="k", base_url=BASE_URL, retry_delay=0.0, max_retries=1) as client:
        job = await client.submit("nano-banana-2", input={"prompt": "x"})
    assert job.request_id == RID
    assert len({c.request.headers["idempotency-key"] for c in route.calls}) == 1


@respx.mock
@pytest.mark.asyncio
async def test_async_submit_gives_up_on_in_progress_and_exposes_the_key() -> None:
    route = respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_in_progress())
    async with AsyncClipia(api_key="k", base_url=BASE_URL, retry_delay=0.0) as client:
        with pytest.raises(ClipiaApiError) as exc:
            await client.submit("nano-banana-2", input={"prompt": "x"})
    assert exc.value.idempotency_key == route.calls[0].request.headers["idempotency-key"]
    assert route.call_count == 21


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_retries_the_final_result_read() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(return_value=_completed())
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"code": "service_unavailable", "message": "x"}}),
            _completed(),
        ]
    )
    async with make_client() as client:
        out = await client.subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0)
    assert out.status == "COMPLETED"


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_errors_carry_the_request_id() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(402, json={"error": {"code": "insufficient_quota", "message": "x"}})
    )
    async with make_client() as client:
        with pytest.raises(ClipiaApiError) as exc:
            await client.subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0)
    assert exc.value.request_id == RID


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_429_with_retry_after_does_not_use_up_the_retries() -> None:
    paced = httpx.Response(
        429, json={"error": {"code": "rate_limit_exceeded"}}, headers={"Retry-After": "0"}
    )
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    status_route = respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        side_effect=[paced] * 8 + [_completed()]
    )
    respx.get(f"{BASE_URL}/v1/requests/{RID}").mock(return_value=_completed())
    async with make_client() as client:
        out = await client.subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=30.0)
    assert out.status == "COMPLETED"
    assert status_route.call_count == 9


@respx.mock
@pytest.mark.asyncio
async def test_async_subscribe_deadline_bounds_a_pause_the_server_asked_for() -> None:
    respx.post(f"{BASE_URL}/v1/models/nano-banana-2").mock(return_value=_queued())
    respx.get(f"{BASE_URL}/v1/requests/{RID}/status").mock(
        return_value=httpx.Response(
            429, json={"error": {"code": "rate_limit_exceeded"}}, headers={"Retry-After": "30"}
        )
    )
    async with make_client() as client:
        with pytest.raises(ClipiaTimeoutError) as exc:
            await asyncio.wait_for(
                client.subscribe("nano-banana-2", input={"prompt": "x"}, poll_interval=0.0, timeout=0.05),
                timeout=5.0,
            )
    assert exc.value.request_id == RID


@respx.mock
@pytest.mark.asyncio
async def test_async_list_requests_passes_filters() -> None:
    route = respx.get(f"{BASE_URL}/v1/requests").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {
                        "request_id": RID,
                        "status": "FAILED",
                        "media_kind": "video",
                        "model": "seedance-2-fast-i2v",
                        "prompt": "x",
                        "preview_url": None,
                        "output": {},
                        "cost": 0,
                        "created_at": "2026-06-01T12:00:00.000Z",
                        "completed_at": "2026-06-01T12:00:30.000Z",
                        "error": {"code": "generation_failed", "message": "Generation failed."},
                    }
                ],
                "has_more": False,
                "next_cursor": None,
            },
        )
    )
    async with make_client() as client:
        page = await client.list_requests(type="video", limit=1)

    assert dict(route.calls.last.request.url.params) == {"type": "video", "limit": "1"}
    assert page.items[0].error == {"code": "generation_failed", "message": "Generation failed."}
    assert page.items[0].is_terminal is True
    assert page.next_cursor is None


# -- avatars (#6655) ------------------------------------------------------------

AVATAR = "3f0c9a52-7d1e-4b8a-9c2f-5e6d7a8b9c01"


@respx.mock
@pytest.mark.asyncio
async def test_async_avatars_mirror_the_sync_resource() -> None:
    created = respx.post(f"{BASE_URL}/v1/avatars").mock(
        return_value=httpx.Response(200, json={"avatar_id": AVATAR})
    )
    card = respx.get(f"{BASE_URL}/v1/avatars/{AVATAR}").mock(
        return_value=httpx.Response(200, json={"avatar_id": AVATAR, "assets": []})
    )
    delete = respx.delete(f"{BASE_URL}/v1/avatars/{AVATAR}").mock(
        return_value=httpx.Response(200, json={"action": "delete", "deleted": True})
    )
    generate = respx.post(f"{BASE_URL}/v1/avatars/{AVATAR}/generate").mock(
        return_value=httpx.Response(
            409,
            json={
                "error": {
                    "type": "idempotency_error",
                    "code": "idempotency_key_reuse",
                    "message": "reuse",
                }
            },
        )
    )
    async with make_client() as client:
        await client.avatars.create({"name": "Mira", "description": "x"})
        assert len(created.calls.last.request.headers["idempotency-key"]) == 36
        # #5943: предел трат — полем тела, как у синхронного клиента.
        await client.avatars.create({"name": "Mira", "description": "x"}, max_credits=50)
        assert json.loads(created.calls.last.request.content)["max_credits"] == 50
        await client.avatars.get(AVATAR, limit=5, include_options=False)
        assert dict(card.calls.last.request.url.params) == {
            "include_options": "false",
            "limit": "5",
        }
        await client.avatars.delete(AVATAR, confirm_name="Mira")
        assert dict(delete.calls.last.request.url.params) == {"confirm_name": "Mira"}
        with pytest.raises(ClipiaApiError) as raised:
            await client.avatars.generate(AVATAR, {"kind": "portrait"}, idempotency_key="k-2")
    assert raised.value.idempotency_key == "k-2"  # type: ignore[attr-defined]
    assert generate.called
