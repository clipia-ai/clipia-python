"""Asynchronous Clipia API client built on ``httpx.AsyncClient``.

Mirrors :class:`clipia.Clipia` with ``async``/``await`` methods.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Dict, Optional, Union
from urllib.parse import quote

import httpx

from ._client import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_DELAY,
    _attach_idempotency_key,
    _avatar_card_query,
    _avatar_delete_query,
    _avatar_path,
    _list_requests_params,
    _new_idempotency_key,
    _parse_retry_after,
    _PollRetries,
    _submit_payload,
    _SubmitRetries,
    _with_max_credits,
    _validate_base_url,
    _validate_retry_config,
)
from ._errors import ClipiaApiError
from ._types import (
    Account,
    AvatarCard,
    AvatarChanged,
    AvatarCreated,
    AvatarDeleted,
    AvatarEstimate,
    AvatarGenerateEstimate,
    AvatarGenerateResponse,
    AvatarList,
    AvatarWardrobeItemAdded,
    AvatarWardrobeItemRemoved,
    EstimateResponse,
    Model,
    ModelList,
    RequestList,
    ResultResponse,
    StatusResponse,
    SubmitResponse,
)
from ._version import __version__

DEFAULT_BASE_URL = "https://api.clipia.ai"
DEFAULT_TIMEOUT = 60.0
DEFAULT_POLL_INTERVAL = 1.0
DEFAULT_SUBSCRIBE_TIMEOUT = 600.0

# An async subscribe callback may be sync or return an awaitable.
AsyncOnQueueUpdate = Callable[[StatusResponse], Union[None, Awaitable[None]]]


def _parse_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    raise ClipiaApiError.from_response(
        response.status_code,
        _parse_json(response),
        retry_after=_parse_retry_after(response),
    )


class _AsyncModels:
    def __init__(self, client: "AsyncClipia") -> None:
        self._client = client

    async def list(self) -> ModelList:
        return await self._client._get_json("/v1/models")

    async def get(self, slug: str) -> Model:
        return await self._client._get_json(f"/v1/models/{quote(slug, safe='')}")

    async def estimate(
        self,
        slug: str,
        input: Dict[str, Any],  # noqa: A002
    ) -> EstimateResponse:
        """Estimate the deterministic credit cost of an ``input`` for a model."""
        response = await self._client._http.post(
            f"/v1/models/{quote(slug, safe='')}/estimate", json={"input": input}
        )
        _raise_for_status(response)
        return EstimateResponse.from_dict(_parse_json(response))


class _AsyncAccount:
    def __init__(self, client: "AsyncClipia") -> None:
        self._client = client

    async def get(self) -> Account:
        return await self._client._get_json("/v1/account")


class _AsyncAvatars:
    """Async mirror of :class:`clipia._client._Avatars` (``client.avatars``)."""

    def __init__(self, client: "AsyncClipia") -> None:
        self._client = client

    async def _post(self, path: str, body: Dict[str, Any], key: Optional[str] = None) -> Any:
        headers = {"Idempotency-Key": key} if key else None
        try:
            response = await self._client._http.post(path, json=body, headers=headers)
            _raise_for_status(response)
        except Exception as exc:  # noqa: BLE001 - re-raised with the key
            if key:
                _attach_idempotency_key(exc, key)
            raise
        return _parse_json(response)

    async def list(self) -> AvatarList:
        return await self._client._get_json("/v1/avatars")

    async def create(
        self,
        body: Dict[str, Any],
        *,
        idempotency_key: Optional[str] = None,
        max_credits: Optional[int] = None,
    ) -> AvatarCreated:
        return await self._post(
            "/v1/avatars",
            _with_max_credits(body, max_credits),
            idempotency_key or _new_idempotency_key(),
        )

    async def estimate(self, body: Dict[str, Any]) -> AvatarEstimate:
        return await self._post("/v1/avatars/estimate", body)

    async def get(
        self,
        avatar_id: str,
        *,
        wait_seconds: Optional[int] = None,
        wait_for: Optional[str] = None,
        include_options: Optional[bool] = None,
        asset_kind: Optional[str] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
    ) -> AvatarCard:
        response = await self._client._http.get(
            _avatar_path(avatar_id),
            params=_avatar_card_query(
                wait_seconds, wait_for, include_options, asset_kind, limit, offset
            ),
        )
        _raise_for_status(response)
        return _parse_json(response)

    async def update(self, avatar_id: str, body: Dict[str, Any]) -> AvatarChanged:
        response = await self._client._http.patch(_avatar_path(avatar_id), json=body)
        _raise_for_status(response)
        return _parse_json(response)

    async def delete(
        self, avatar_id: str, *, confirm_name: str, delete_photos: Optional[bool] = None
    ) -> AvatarDeleted:
        response = await self._client._http.delete(
            _avatar_path(avatar_id), params=_avatar_delete_query(confirm_name, delete_photos)
        )
        _raise_for_status(response)
        return _parse_json(response)

    async def generate(
        self,
        avatar_id: str,
        body: Dict[str, Any],
        *,
        idempotency_key: Optional[str] = None,
        max_credits: Optional[int] = None,
    ) -> AvatarGenerateResponse:
        return await self._post(
            f"{_avatar_path(avatar_id)}/generate",
            _with_max_credits(body, max_credits),
            idempotency_key or _new_idempotency_key(),
        )

    async def estimate_generate(
        self, avatar_id: str, body: Dict[str, Any]
    ) -> AvatarGenerateEstimate:
        return await self._post(f"{_avatar_path(avatar_id)}/generate/estimate", body)

    async def add_wardrobe_item(self, body: Dict[str, Any]) -> AvatarWardrobeItemAdded:
        return await self._post("/v1/avatars/wardrobe", body)

    async def remove_wardrobe_item(self, wardrobe_item_id: str) -> AvatarWardrobeItemRemoved:
        response = await self._client._http.delete(
            f"/v1/avatars/wardrobe/{quote(wardrobe_item_id, safe='')}"
        )
        _raise_for_status(response)
        return _parse_json(response)


class AsyncClipia:
    """Asynchronous client for the Clipia public API.

    Example:
        >>> async with AsyncClipia(api_key="clipia_live_...") as client:
        ...     result = await client.subscribe("nano-banana-2", input={"prompt": "a cat"})
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: Union[float, httpx.Timeout, None] = DEFAULT_TIMEOUT,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_delay: float = DEFAULT_RETRY_DELAY,
    ) -> None:
        """See :class:`clipia.Clipia` for ``max_retries`` / ``retry_delay``."""
        if not api_key:
            raise ValueError("api_key is required")
        _validate_retry_config(max_retries, retry_delay)
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        # Protected: never expose the key via ``vars()``/``pprint``/repr.
        self._api_key = api_key
        self.base_url = _validate_base_url(base_url)
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": f"clipia-sdk-python/{__version__}",
            },
        )
        self.models = _AsyncModels(self)
        self.account = _AsyncAccount(self)
        self.avatars = _AsyncAvatars(self)

    def __repr__(self) -> str:
        # Deliberately omit the API key so it never leaks via repr/logging.
        return f"AsyncClipia(base_url={self.base_url!r})"

    __str__ = __repr__

    # -- context manager / lifecycle ------------------------------------
    async def __aenter__(self) -> "AsyncClipia":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        await self._http.aclose()

    # -- low-level helpers ----------------------------------------------
    async def _get_json(self, path: str) -> Any:
        response = await self._http.get(path)
        _raise_for_status(response)
        return _parse_json(response)

    # -- queue API ------------------------------------------------------
    async def submit(
        self,
        model: str,
        input: Dict[str, Any],  # noqa: A002
        *,
        webhook_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        max_credits: Optional[int] = None,
    ) -> SubmitResponse:
        """Queue a generation; transient failures are retried with the same
        ``Idempotency-Key`` (see :meth:`clipia.Clipia.submit`)."""
        body, headers = _submit_payload(
            input, webhook_url, idempotency_key, max_credits
        )
        path = f"/v1/models/{quote(model, safe='')}"
        retries = _SubmitRetries(self.max_retries, self.retry_delay)
        while True:
            try:
                response = await self._http.post(path, json=body, headers=headers)
                _raise_for_status(response)
                return SubmitResponse.from_dict(_parse_json(response))
            except Exception as exc:  # noqa: BLE001 - re-raised unless transient
                _attach_idempotency_key(exc, headers["Idempotency-Key"])
                delay = retries.next_delay(exc)
                if delay is None:
                    raise
                await asyncio.sleep(delay)

    async def status(self, request_id: str) -> StatusResponse:
        response = await self._http.get(
            f"/v1/requests/{quote(request_id, safe='')}/status"
        )
        _raise_for_status(response)
        return StatusResponse.from_dict(_parse_json(response))

    async def result(self, request_id: str) -> ResultResponse:
        response = await self._http.get(f"/v1/requests/{quote(request_id, safe='')}")
        if response.status_code == 202:
            return ResultResponse.from_dict(_parse_json(response), pending=True)
        _raise_for_status(response)
        return ResultResponse.from_dict(_parse_json(response))

    async def list_requests(
        self,
        *,
        type: Optional[str] = None,  # noqa: A002 - mirrors the API query parameter
        status: Optional[str] = None,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
    ) -> RequestList:
        """Own generations of the key's account, newest first (``GET /v1/requests``,
        scope ``read``). See :meth:`Clipia.list_requests`."""
        response = await self._http.get(
            "/v1/requests", params=_list_requests_params(type, status, limit, cursor)
        )
        _raise_for_status(response)
        return RequestList.from_dict(_parse_json(response))

    async def subscribe(
        self,
        model: str,
        input: Dict[str, Any],  # noqa: A002
        *,
        webhook_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        max_credits: Optional[int] = None,
        on_queue_update: Optional[AsyncOnQueueUpdate] = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = DEFAULT_SUBSCRIBE_TIMEOUT,
    ) -> ResultResponse:
        """Submit then poll until a terminal status (see
        :meth:`clipia.Clipia.subscribe`). ``on_queue_update`` may be a sync
        callback or an async coroutine function."""
        job = await self.submit(
            model,
            input,
            webhook_url=webhook_url,
            idempotency_key=idempotency_key,
            max_credits=max_credits,
        )
        retries = _PollRetries(job.request_id, timeout, poll_interval)
        while True:
            status = await self._poll_step(lambda: self.status(job.request_id), retries)
            if on_queue_update is not None:
                maybe = on_queue_update(status)
                if asyncio.iscoroutine(maybe):
                    await maybe
            if status.is_terminal:
                return await self._poll_step(lambda: self.result(job.request_id), retries)
            retries.raise_if_past_deadline()
            await asyncio.sleep(retries.bounded(poll_interval))

    async def _poll_step(
        self, call: Callable[[], Awaitable[Any]], retries: _PollRetries
    ) -> Any:
        """One read of ``subscribe`` under the shared transient-retry policy."""
        while True:
            try:
                value = await call()
                retries.succeeded()
                return value
            except Exception as exc:  # noqa: BLE001 - re-raised unless transient
                delay = retries.next_delay(exc)
                if delay is None:
                    raise
                retries.raise_if_past_deadline(exc)
                await asyncio.sleep(delay)
                retries.raise_if_past_deadline(exc)


__all__ = ["AsyncClipia"]
