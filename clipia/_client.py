"""Synchronous Clipia API client built on ``httpx.Client``."""

from __future__ import annotations

import random
import re
import time
import uuid
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Optional, Union
from urllib.parse import quote

import httpx

from ._errors import ClipiaApiError, ClipiaTimeoutError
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

# Transient failures during polling are retried (bounded) so a single blip on an
# in-flight request never loses the request_id.
TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_POLL_RETRIES = 4
MAX_POLL_BACKOFF = 30.0
# ``submit`` retries transient failures too, reusing ONE Idempotency-Key per
# call, so a retry can never enqueue or charge twice.
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_DELAY = 0.5
# How long ``submit`` keeps repeating ``409 request_in_progress``. The server
# answers a POST within 60 s (longer requests are cut at the edge), so after this
# window the first attempt has either finished or died. The attempt limit is for
# a base delay of zero.
IN_PROGRESS_RETRY_WINDOW = 60.0
MAX_IN_PROGRESS_BACKOFF = 5.0
MAX_IN_PROGRESS_RETRIES = 20

OnQueueUpdate = Callable[[StatusResponse], None]


def _new_idempotency_key() -> str:
    return str(uuid.uuid4())


_LOCAL_HTTP_RE = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?(/|$)")


def _validate_base_url(base_url: str) -> str:
    """Reject non-HTTPS base URLs so the API key never travels in cleartext.

    ``http://localhost`` and ``http://127.0.0.1`` (with optional port/path) are
    allowed for local development. The host must be *exactly* localhost /
    127.0.0.1 — a lookalike like ``http://localhost.evil.com`` is rejected.
    Anything else must be ``https://``.
    """
    normalized = base_url.rstrip("/")
    lowered = normalized.lower()
    if lowered.startswith("https://"):
        return normalized
    if _LOCAL_HTTP_RE.match(lowered):
        return normalized
    raise ValueError(
        "base_url must use https:// (the API key is sent as a Bearer token "
        "and would leak in cleartext over http). Only http://localhost and "
        "http://127.0.0.1 are allowed for local development. "
        f"Got: {base_url!r}"
    )


def _parse_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _parse_retry_after(response: httpx.Response) -> Optional[float]:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or HTTP-date) to
    seconds. Returns ``None`` when absent or unparseable."""
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    raw = raw.strip()
    try:
        seconds = float(raw)
        return seconds if seconds >= 0 else None
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    delta = when.timestamp() - time.time()
    return delta if delta > 0 else 0.0


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    raise ClipiaApiError.from_response(
        response.status_code,
        _parse_json(response),
        retry_after=_parse_retry_after(response),
    )


def _is_retryable_poll_error(exc: Exception) -> bool:
    """Transient errors worth retrying mid-poll: throttling/5xx or a network
    failure (httpx ``TransportError``)."""
    if isinstance(exc, ClipiaApiError):
        return exc.status in TRANSIENT_STATUSES
    return isinstance(exc, httpx.TransportError)


def _is_request_in_progress(exc: Exception) -> bool:
    """The answer to a repeated key while the first attempt is still processed."""
    return (
        isinstance(exc, ClipiaApiError)
        and exc.status == 409
        and exc.code == "request_in_progress"
    )


def _poll_backoff(
    exc: Exception,
    attempt: int,
    poll_interval: float,
    cap: float = MAX_POLL_BACKOFF,
) -> float:
    """Delay before the next retry: server-provided ``Retry-After`` if present,
    otherwise capped exponential backoff seeded by ``poll_interval`` with jitter
    and a floor — a uniform random value between half and all of
    ``min(poll_interval * 2 ** attempt, cap)``. The random half keeps clients
    that failed at the same moment from retrying at the same moment again; the
    floor keeps a small retry budget from being spent within the first instants
    of an outage."""
    if isinstance(exc, ClipiaApiError) and exc.retry_after is not None:
        return exc.retry_after
    ceiling = min(poll_interval * (2 ** attempt), cap)
    if ceiling <= 0:
        return 0.0
    return ceiling / 2 + random.random() * (ceiling / 2)


def _attach_idempotency_key(exc: Exception, key: str) -> None:
    """The caller's only way to reach a job after a failed ``submit`` is its key:
    keep it on the exception, an ``httpx`` one included."""
    exc.idempotency_key = key  # type: ignore[attr-defined]


class _SubmitRetries:
    """Retry decisions of ONE ``submit`` call, shared by both clients."""

    def __init__(self, max_retries: int, retry_delay: float) -> None:
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._attempt = 0
        self._in_progress_attempt = 0
        self._in_progress_since: Optional[float] = None

    def next_delay(self, exc: Exception) -> Optional[float]:
        """Seconds to wait before the next attempt; ``None`` means give up."""
        if _is_request_in_progress(exc):
            # An earlier attempt of this call (one that timed out, say) is still
            # being processed. It is not a failure and has its own wait: giving
            # up here would leave a running, charged job without a ``request_id``.
            now = time.monotonic()
            if self._in_progress_since is None:
                self._in_progress_since = now
            if (
                self._max_retries == 0
                or self._in_progress_attempt >= MAX_IN_PROGRESS_RETRIES
                or now - self._in_progress_since >= IN_PROGRESS_RETRY_WINDOW
            ):
                return None
            delay = _poll_backoff(
                exc, self._in_progress_attempt, self._retry_delay, MAX_IN_PROGRESS_BACKOFF
            )
            self._in_progress_attempt += 1
            return delay
        if not _is_retryable_poll_error(exc) or self._attempt >= self._max_retries:
            return None
        delay = _poll_backoff(exc, self._attempt, self._retry_delay)
        self._attempt += 1
        return delay


class _PollRetries:
    """Retry decisions and the deadline of ONE ``subscribe`` call, shared by both
    clients. A single 5xx/429/network blip on an in-flight request must not lose
    the ``request_id``, and neither may one on the final read of a finished,
    charged result."""

    def __init__(self, request_id: str, timeout: float, poll_interval: float) -> None:
        self.request_id = request_id
        self._timeout = timeout
        self._poll_interval = poll_interval
        self._deadline = time.monotonic() + timeout
        self._failures = 0

    def succeeded(self) -> None:
        self._failures = 0

    def next_delay(self, exc: Exception) -> Optional[float]:
        """Seconds to wait before the next attempt; ``None`` means give up. The
        exception gets the ``request_id`` either way."""
        if isinstance(exc, ClipiaApiError):
            exc.request_id = self.request_id
        if not _is_retryable_poll_error(exc):
            return None
        # A 429 with ``Retry-After`` is the server pacing us, not a failure: it
        # must not use up the retries meant for an outage. The deadline still
        # bounds how long this can go on.
        paced = (
            isinstance(exc, ClipiaApiError)
            and exc.status == 429
            and exc.retry_after is not None
        )
        if not paced:
            if self._failures >= MAX_POLL_RETRIES:
                return None
            self._failures += 1
        return self.bounded(_poll_backoff(exc, self._failures, self._poll_interval))

    def bounded(self, delay: float) -> float:
        """No pause outlasts the deadline, not even one the server asked for."""
        return min(delay, max(0.0, self._deadline - time.monotonic()))

    def raise_if_past_deadline(self, cause: Optional[Exception] = None) -> None:
        if time.monotonic() >= self._deadline:
            raise ClipiaTimeoutError(self.request_id, self._timeout) from cause


def _list_requests_params(
    type: Optional[str],  # noqa: A002 - mirrors the API query parameter
    status: Optional[str],
    limit: Optional[int],
    cursor: Optional[str],
) -> Dict[str, str]:
    params: Dict[str, str] = {}
    if type is not None:
        params["type"] = type
    if status is not None:
        params["status"] = status
    if limit is not None:
        params["limit"] = str(limit)
    if cursor is not None:
        params["cursor"] = cursor
    return params


def _validate_retry_config(max_retries: int, retry_delay: float) -> None:
    if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
        raise ValueError("max_retries must be a non-negative integer")
    if not isinstance(retry_delay, (int, float)) or retry_delay < 0:
        raise ValueError("retry_delay must be a non-negative number")


def _submit_payload(
    input: Dict[str, Any],  # noqa: A002
    webhook_url: Optional[str],
    idempotency_key: Optional[str],
    max_credits: Optional[int] = None,
) -> tuple:
    """Body and headers of a submit call. The Idempotency-Key is fixed once per
    call so every retry of that call resolves to the same ``request_id``."""
    body: Dict[str, Any] = {"input": input}
    if webhook_url is not None:
        body["webhook_url"] = webhook_url
    if max_credits is not None:
        body["max_credits"] = max_credits
    headers = {"Idempotency-Key": idempotency_key or _new_idempotency_key()}
    return body, headers


class _Models:
    """Sub-resource: ``client.models.list()`` / ``client.models.get(slug)`` /
    ``client.models.estimate(slug, input)``."""

    def __init__(self, client: "Clipia") -> None:
        self._client = client

    def list(self) -> ModelList:
        return self._client._get_json("/v1/models")

    def get(self, slug: str) -> Model:
        return self._client._get_json(f"/v1/models/{quote(slug, safe='')}")

    def estimate(
        self,
        slug: str,
        input: Dict[str, Any],  # noqa: A002 - mirrors the API/contract field
    ) -> EstimateResponse:
        """Estimate the deterministic credit cost of an ``input`` for a model."""
        response = self._client._http.post(
            f"/v1/models/{quote(slug, safe='')}/estimate", json={"input": input}
        )
        _raise_for_status(response)
        return EstimateResponse.from_dict(_parse_json(response))


class _Account:
    """Sub-resource: ``client.account.get()``."""

    def __init__(self, client: "Clipia") -> None:
        self._client = client

    def get(self) -> Account:
        return self._client._get_json("/v1/account")


def _avatar_path(avatar_id: str) -> str:
    return f"/v1/avatars/{quote(avatar_id, safe='')}"


def _with_max_credits(body: Dict[str, Any], max_credits: Optional[int]) -> Dict[str, Any]:
    """Тело платного вызова аватаров с пределом трат (#5943), как у ``submit()``."""
    if max_credits is None:
        return body
    return {**body, "max_credits": max_credits}


def _avatar_card_query(
    wait_seconds: Optional[int],
    wait_for: Optional[str],
    include_options: Optional[bool],
    asset_kind: Optional[str],
    limit: Optional[int],
    offset: Optional[int],
) -> Dict[str, str]:
    """Query of ``GET /v1/avatars/{avatar_id}``; ``None`` leaves a field out."""
    query: Dict[str, str] = {}
    for name, value in (
        ("wait_seconds", wait_seconds),
        ("wait_for", wait_for),
        ("include_options", include_options),
        ("asset_kind", asset_kind),
        ("limit", limit),
        ("offset", offset),
    ):
        if value is None:
            continue
        query[name] = ("true" if value else "false") if isinstance(value, bool) else str(value)
    return query


def _avatar_delete_query(confirm_name: str, delete_photos: Optional[bool]) -> Dict[str, str]:
    if not isinstance(confirm_name, str) or not confirm_name:
        raise ValueError("avatars.delete: confirm_name (the avatar's exact name) is required")
    query = {"confirm_name": confirm_name}
    if delete_photos is not None:
        query["delete_photos"] = "true" if delete_photos else "false"
    return query


class _Avatars:
    """Sub-resource: ``client.avatars`` — avatars of the Avatars section
    (``/v1/avatars``, the same logic as the MCP avatar tools).

    Paid calls (``create``, ``generate``) send one ``Idempotency-Key`` per call
    (pass ``idempotency_key`` to retry safely; it is kept on the exception).
    A test key reads and estimates, but does not create or change avatars."""

    def __init__(self, client: "Clipia") -> None:
        self._client = client

    def _post(self, path: str, body: Dict[str, Any], key: Optional[str] = None) -> Any:
        headers = {"Idempotency-Key": key} if key else None
        try:
            response = self._client._http.post(path, json=body, headers=headers)
            _raise_for_status(response)
        except Exception as exc:  # noqa: BLE001 - re-raised with the key
            if key:
                _attach_idempotency_key(exc, key)
            raise
        return _parse_json(response)

    def list(self) -> AvatarList:
        return self._client._get_json("/v1/avatars")

    def create(
        self,
        body: Dict[str, Any],
        *,
        idempotency_key: Optional[str] = None,
        max_credits: Optional[int] = None,
    ) -> AvatarCreated:
        """Create an avatar from 1–4 photos (both consent flags confirmed by the
        user) or a ``description``; spends credits (the portrait now, the
        character sheet when the portrait is ready). ``max_credits`` is the
        spending limit of the call: above it — ``402 cost_exceeds_limit``,
        nothing is created or charged."""
        return self._post(
            "/v1/avatars",
            _with_max_credits(body, max_credits),
            idempotency_key or _new_idempotency_key(),
        )

    def estimate(self, body: Dict[str, Any]) -> AvatarEstimate:
        """Price of ``create``; creates and charges nothing."""
        return self._post("/v1/avatars/estimate", body)

    def get(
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
        response = self._client._http.get(
            _avatar_path(avatar_id),
            params=_avatar_card_query(
                wait_seconds, wait_for, include_options, asset_kind, limit, offset
            ),
        )
        _raise_for_status(response)
        return _parse_json(response)

    def update(self, avatar_id: str, body: Dict[str, Any]) -> AvatarChanged:
        """One change per call: ``name``, ``voice_id`` or ``portrait_asset_id``."""
        response = self._client._http.patch(_avatar_path(avatar_id), json=body)
        _raise_for_status(response)
        return _parse_json(response)

    def delete(
        self, avatar_id: str, *, confirm_name: str, delete_photos: Optional[bool] = None
    ) -> AvatarDeleted:
        """Delete for good; ``confirm_name`` must equal the avatar's name."""
        response = self._client._http.delete(
            _avatar_path(avatar_id), params=_avatar_delete_query(confirm_name, delete_photos)
        )
        _raise_for_status(response)
        return _parse_json(response)

    def generate(
        self,
        avatar_id: str,
        body: Dict[str, Any],
        *,
        idempotency_key: Optional[str] = None,
        max_credits: Optional[int] = None,
    ) -> AvatarGenerateResponse:
        """Start works with a ready avatar (``kind`` and its fields); read each
        ``request_id`` with :meth:`Clipia.result`. ``max_credits`` is the
        spending limit of the call: above the section quote — ``402
        cost_exceeds_limit``, nothing is started or charged."""
        return self._post(
            f"{_avatar_path(avatar_id)}/generate",
            _with_max_credits(body, max_credits),
            idempotency_key or _new_idempotency_key(),
        )

    def estimate_generate(self, avatar_id: str, body: Dict[str, Any]) -> AvatarGenerateEstimate:
        """Price of ``generate``; ``credits`` is ``None`` when your file sets it."""
        return self._post(f"{_avatar_path(avatar_id)}/generate/estimate", body)

    def add_wardrobe_item(self, body: Dict[str, Any]) -> AvatarWardrobeItemAdded:
        return self._post("/v1/avatars/wardrobe", body)

    def remove_wardrobe_item(self, wardrobe_item_id: str) -> AvatarWardrobeItemRemoved:
        response = self._client._http.delete(
            f"/v1/avatars/wardrobe/{quote(wardrobe_item_id, safe='')}"
        )
        _raise_for_status(response)
        return _parse_json(response)


class Clipia:
    """Synchronous client for the Clipia public API.

    Example:
        >>> client = Clipia(api_key="clipia_live_...")
        >>> job = client.submit("nano-banana-2", input={"prompt": "a cat"})
        >>> result = client.subscribe("nano-banana-2", input={"prompt": "a cat"})
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: Union[float, httpx.Timeout, None] = DEFAULT_TIMEOUT,
        transport: Optional[httpx.BaseTransport] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_delay: float = DEFAULT_RETRY_DELAY,
    ) -> None:
        """``max_retries`` — transient ``submit`` retries (network error, timeout,
        429, 500/502/503/504) with the same ``Idempotency-Key``.
        ``409 request_in_progress`` has its own wait of up to 60 s and does not
        use this budget; ``0`` disables every retry of ``submit``.
        ``retry_delay`` — base (seconds) of the capped exponential backoff with
        jitter used when the server sent no ``Retry-After``."""
        if not api_key:
            raise ValueError("api_key is required")
        _validate_retry_config(max_retries, retry_delay)
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        # Protected: never expose the key via ``vars()``/``pprint``/repr.
        self._api_key = api_key
        self.base_url = _validate_base_url(base_url)
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": f"clipia-sdk-python/{__version__}",
            },
        )
        self.models = _Models(self)
        self.account = _Account(self)
        self.avatars = _Avatars(self)

    def __repr__(self) -> str:
        # Deliberately omit the API key so it never leaks via repr/logging.
        return f"Clipia(base_url={self.base_url!r})"

    __str__ = __repr__

    # -- context manager / lifecycle ------------------------------------
    def __enter__(self) -> "Clipia":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # -- low-level helpers ----------------------------------------------
    def _get_json(self, path: str) -> Any:
        response = self._http.get(path)
        _raise_for_status(response)
        return _parse_json(response)

    # -- queue API ------------------------------------------------------
    def submit(
        self,
        model: str,
        input: Dict[str, Any],  # noqa: A002 - mirrors the API/contract field
        *,
        webhook_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        max_credits: Optional[int] = None,
    ) -> SubmitResponse:
        """Queue a generation. Returns immediately with a ``request_id``.

        Transient failures are retried up to ``max_retries`` times with the
        same ``Idempotency-Key`` (auto-generated once per call unless given),
        so a retry can never enqueue or charge twice. ``409 request_in_progress``
        — the first attempt is still being processed — is waited out for up to
        60 s. The exception of a failed call carries ``idempotency_key``.

        ``max_credits`` is the spending limit of this call: when the estimated
        cost (the price ``models.estimate`` returns) is above it, the API
        answers ``402 cost_exceeds_limit`` (``error.cost`` in ``body``) and
        starts and charges nothing.
        """
        body, headers = _submit_payload(
            input, webhook_url, idempotency_key, max_credits
        )
        path = f"/v1/models/{quote(model, safe='')}"
        retries = _SubmitRetries(self.max_retries, self.retry_delay)
        while True:
            try:
                response = self._http.post(path, json=body, headers=headers)
                _raise_for_status(response)
                return SubmitResponse.from_dict(_parse_json(response))
            except Exception as exc:  # noqa: BLE001 - re-raised unless transient
                _attach_idempotency_key(exc, headers["Idempotency-Key"])
                delay = retries.next_delay(exc)
                if delay is None:
                    raise
                time.sleep(delay)

    def status(self, request_id: str) -> StatusResponse:
        """Fetch the current status of a queued request."""
        response = self._http.get(
            f"/v1/requests/{quote(request_id, safe='')}/status"
        )
        _raise_for_status(response)
        return StatusResponse.from_dict(_parse_json(response))

    def result(self, request_id: str) -> ResultResponse:
        """Fetch the result. Non-terminal requests come back with ``pending=True``
        (HTTP ``202``); terminal ones (``COMPLETED``/``FAILED``) carry the final
        payload."""
        response = self._http.get(f"/v1/requests/{quote(request_id, safe='')}")
        if response.status_code == 202:
            return ResultResponse.from_dict(_parse_json(response), pending=True)
        _raise_for_status(response)
        return ResultResponse.from_dict(_parse_json(response))

    def list_requests(
        self,
        *,
        type: Optional[str] = None,  # noqa: A002 - mirrors the API query parameter
        status: Optional[str] = None,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
    ) -> RequestList:
        """Own generations of the key's account, newest first (``GET /v1/requests``,
        scope ``read``). Filter by ``type`` (``image``, ``video``, ``audio``,
        ``music``) and ``status``; follow ``next_cursor`` until it is ``None``."""
        response = self._http.get(
            "/v1/requests", params=_list_requests_params(type, status, limit, cursor)
        )
        _raise_for_status(response)
        return RequestList.from_dict(_parse_json(response))

    def subscribe(
        self,
        model: str,
        input: Dict[str, Any],  # noqa: A002
        *,
        webhook_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        max_credits: Optional[int] = None,
        on_queue_update: Optional[OnQueueUpdate] = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = DEFAULT_SUBSCRIBE_TIMEOUT,
    ) -> ResultResponse:
        """High-level helper: submit then poll until a terminal status.

        Calls ``on_queue_update`` (if given) on every poll with the latest
        :class:`StatusResponse`. Raises :class:`ClipiaTimeoutError` if the
        request does not finish within ``timeout`` seconds: no pause outlasts
        it, though a request in flight can overrun it by the client's HTTP
        timeout. A :class:`ClipiaApiError` raised after a successful submit
        carries ``request_id``.
        """
        job = self.submit(
            model,
            input,
            webhook_url=webhook_url,
            idempotency_key=idempotency_key,
            max_credits=max_credits,
        )
        retries = _PollRetries(job.request_id, timeout, poll_interval)
        while True:
            status = self._poll_step(lambda: self.status(job.request_id), retries)
            if on_queue_update is not None:
                on_queue_update(status)
            if status.is_terminal:
                return self._poll_step(lambda: self.result(job.request_id), retries)
            retries.raise_if_past_deadline()
            time.sleep(retries.bounded(poll_interval))

    def _poll_step(self, call: Callable[[], Any], retries: _PollRetries) -> Any:
        """One read of ``subscribe`` under the shared transient-retry policy."""
        while True:
            try:
                value = call()
                retries.succeeded()
                return value
            except Exception as exc:  # noqa: BLE001 - re-raised unless transient
                delay = retries.next_delay(exc)
                if delay is None:
                    raise
                retries.raise_if_past_deadline(exc)
                time.sleep(delay)
                retries.raise_if_past_deadline(exc)


__all__ = ["Clipia"]
