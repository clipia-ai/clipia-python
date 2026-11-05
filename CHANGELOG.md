# Changelog — clipia (Python)

## 1.6.0 — Unreleased

- `submit()` waits out `409 request_in_progress` (an earlier attempt of the call,
  one that timed out for example, is still being processed): up to 60 s with the
  same `Idempotency-Key`, outside the `max_retries` budget. `max_retries=0`
  disables this wait too.
- `ClipiaApiError` gained `idempotency_key` (every error from `submit()` /
  `subscribe()` while submitting: the job may already be running, repeat with
  this key instead of creating a second one; `httpx` transport errors carry the
  attribute too) and `request_id` (every error `subscribe()` raises after a
  successful submit).
- `subscribe()`: the final `result()` read retries transient failures like a
  status poll; a `429` with `Retry-After` no longer uses up the consecutive
  failure budget; no pause outlasts the `timeout` deadline, including one the
  server asked for.
- Retry backoff uses jitter with a floor: the wait before a retry of `submit()`
  and before a retry of a transient polling error is a uniform random value
  between half and all of `min(base * 2 ** attempt, 30 s)` instead of the exact
  exponential value, so clients that failed together no longer retry together.
  `Retry-After` still wins when the server sends it. The per-request HTTP
  `timeout` (default 60 s) is unchanged.
- Types: `queue_position` on `SubmitResponse` / `StatusResponse` documented as
  deprecated — the API always returns `0`; rely on `status` / `progress`.
- Package metadata: the `Documentation` link points to the developer docs
  (`https://clipia.ai/en/docs`) instead of the API discovery document.

## 1.5.0 — 2026-10-13

- Types: `InputWarning` and `warnings` (a list, empty when nothing was ignored)
  on `SubmitResponse` and `EstimateResponse` — `input` keys the model will not
  apply (a typo, a parameter of another model). The request is still accepted
  and handled exactly as before.

## 1.4.0 — 2026-10-12

- Types: `ModelPricing.estimate_required` (the price depends on the input:
  call `estimate`); audio results document `output["audios"]` (every track —
  music models return several variants; the first equals `audio`);
  `ResultResponse.cost` documented as the charged amount (0 for `FAILED` /
  `CANCELED`).

## 1.3.0 — 2026-10-09

- `submit()` / `subscribe()` retry transient failures (network error, 429,
  500/502/503/504) up to `max_retries` times (default 2) reusing **one**
  `Idempotency-Key` per call, so a retry never enqueues or charges twice.
  `Retry-After` is honored; otherwise capped exponential backoff seeded by
  `retry_delay` (default 0.5 s). Both knobs are constructor arguments of
  `Clipia` and `AsyncClipia`; `max_retries=0` restores the previous behaviour.
- README: speech and music example, error table (`subscription_required`,
  `concurrency_limit_exceeded`, `webhook_url_invalid`, `model_not_found`),
  audio catalog fields (`type == "audio"`, `text_limits`), MCP tool list with
  `generate_audio` / `generate_music`.
- Audio results document `output["audio"]["format"]` (container derived from
  the CDN file extension; absent when unknown).
- Internal comments reworded to describe the OpenAI-compatible catalog format.
