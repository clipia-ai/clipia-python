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
    EstimateResponse,
    Model,
    ModelList,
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


def _validate_retry_config(max_retries: int, retry_delay: float) -> None:
    if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
        raise ValueError("max_retries must be a non-negative integer")
    if not isinstance(retry_delay, (int, float)) or retry_delay < 0:
        raise ValueError("retry_delay must be a non-negative number")


def _submit_payload(
    input: Dict[str, Any],  # noqa: A002
    webhook_url: Optional[str],
    idempotency_key: Optional[str],
) -> tuple:
    """Body and headers of a submit call. The Idempotency-Key is fixed once per
    call so every retry of that call resolves to the same ``request_id``."""
    body: Dict[str, Any] = {"input": input}
    if webhook_url is not None:
        body["webhook_url"] = webhook_url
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
    ) -> SubmitResponse:
        """Queue a generation. Returns immediately with a ``request_id``.

        Transient failures are retried up to ``max_retries`` times with the
        same ``Idempotency-Key`` (auto-generated once per call unless given),
        so a retry can never enqueue or charge twice. ``409 request_in_progress``
        — the first attempt is still being processed — is waited out for up to
        60 s. The exception of a failed call carries ``idempotency_key``.
        """
        body, headers = _submit_payload(input, webhook_url, idempotency_key)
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

    def subscribe(
        self,
        model: str,
        input: Dict[str, Any],  # noqa: A002
        *,
        webhook_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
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
