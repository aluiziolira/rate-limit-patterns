# API Contract

This document describes the public API surface and the semantic contract for
rate-limit results and headers.

## Installation Paths

- Minimal (local backend only): `pip install rate-limit-patterns`
- Redis backend: `pip install rate-limit-patterns[redis]`
- ASGI middleware (Starlette): `pip install rate-limit-patterns[asgi]`
- FastAPI dependency: `pip install rate-limit-patterns[fastapi]`

## Public Entrypoints

- `RateLimiter` (facade; supports `async with` and forwards `initialize()`/`close()`)
- `SyncRateLimiter` (blocking facade; supports `with` and forwards `initialize()`/`close()`)
- `LocalBackend` (in-memory)
- `RedisBackend` (distributed; requires `redis` extra)
- `SyncLocalBackend` (blocking in-memory)
- `SyncRedisBackend` (blocking Redis)
- `backend.build_redis_cluster_key` (Redis Cluster hash-tag helper)
- `RateLimitEvent` (observability event model)
- `rate_limit` decorator
- `middleware.asgi.RateLimitMiddleware` (requires `asgi` extra)
- `middleware.fastapi.RateLimitDependency` (requires `fastapi` extra)

## Lifecycle (Redis)

Call `initialize()` during application startup and `close()` on shutdown. For
apps that already use `RateLimiter`, `async with` handles this automatically.

```python
backend = RedisBackend(url="redis://localhost:6379/0")
await backend.initialize()
# use backend ...
await backend.close()
```

`RedisBackend.close()` closes clients created from a URL. If you inject a
client, manage its shutdown yourself.

## Redis Cluster Key Hashing

Sliding Window Log uses two Redis keys: the window zset (`<key>`) and a sequence
counter (`<key>:seq`). In Redis Cluster, both keys must map to the same hash
slot. Ensure the rate-limit key includes a shared hash tag (e.g.,
`rate:{user}:window` and the derived `rate:{user}:window:seq`).

Use `backend.build_redis_cluster_key()` to construct tagged keys, or enable
`RedisBackend(cluster_mode=True)` to enforce hash tags at runtime.

Example:

```python
from rate_limit_patterns.backend import build_redis_cluster_key

key = build_redis_cluster_key(prefix="rate", tag="user:42", suffix="window")
# key == "rate:{user:42}:window"
```

## RedisBackend URL Configuration

When using `RedisBackend(url=...)`, the backend creates its own connection pool.
To avoid connection exhaustion under load, set explicit pool limits and health
checks:

- `max_connections`: hard cap on open connections.
- `socket_keepalive`: enable TCP keepalive for long-lived connections.
- `health_check_interval`: seconds between connection health checks.
- `socket_timeout` / `socket_connect_timeout`: timeouts for IO and connect.
- `cluster_mode`: enforce hash-tagged keys for Sliding Window Log on Redis Cluster.

These options are ignored when `client=` is provided. For advanced setups
(Redis Cluster, TLS, custom pools), inject a pre-configured client instead.

## Lifecycle (Synchronous)

```python
backend = SyncLocalBackend()
backend.initialize()
# use backend ...
backend.close()
```

`SyncRedisBackend.close()` delegates to the supplied client's `close()` method
when present.

## RateLimitConfig

Fields:

- `algorithm`: `"token_bucket" | "sliding_window" | "leaky_bucket"`
- `limit`: integer rate per period
- `period`: window length in seconds
- `burst_size`: optional capacity override
- `cleanup_interval`: local backend cleanup cadence (seconds; <= 0 disables periodic cleanup)
- `suppress_warnings`: disable configuration warnings for high-memory settings

`RateLimitConfig` emits a `RuntimeWarning` when Sliding Window Log limits exceed
1000 requests per window, unless `suppress_warnings=True`.

## Local Backend Cleanup

For `LocalBackend`, a background cleanup task starts lazily on the first
`check_and_increment()` call when `cleanup_interval > 0`. You can still call
`initialize()`/`close()` to control lifecycle explicitly.

## Time Override Semantics

- `now=None` uses the backend time source (monotonic wall time for local, Redis `TIME` for Redis).
- `now=0.0` is treated as an explicit Unix timestamp override (epoch 0), not as a sentinel.

Algorithm semantics:

- **Token bucket**
  - `limit` = refill amount per `period`
  - `burst_size` = bucket capacity (defaults to `limit`)
- **Leaky bucket**
  - `limit` = leak rate per `period`
  - `burst_size` = queue capacity (defaults to `limit`)
- **Sliding Window Log**
  - `burst_size` is ignored

## RateLimitResult

Fields:

- `allowed`: request is permitted
- `remaining`: non-negative integer capacity remaining
- `retry_after`: seconds until the next request can be allowed (set when denied)
- `reset_at`: Unix timestamp (seconds) for the next reset boundary
- `request_count`: algorithm-specific occupancy count

Per-algorithm result semantics:

- **Token bucket**
  - `remaining` = `floor(tokens_remaining)`
  - `retry_after` = time until at least one token is available
  - `reset_at` = time when the bucket is fully refilled
  - `request_count` = `floor(burst_size - tokens_remaining)`
  - Note: `request_count` can exceed `limit` when `burst_size > limit`
- **Sliding Window Log**
  - `remaining` = `limit - requests_in_window`
  - `retry_after` = time until the oldest request expires (when denied)
  - `reset_at` = time when the oldest request expires
  - `request_count` = `requests_in_window`
  - Boundary: timestamps at `now - period` are excluded (window is `(now - period, now]`)
- **Leaky bucket**
  - `remaining` = `floor(capacity - queue_size)`
  - `retry_after` = time until one slot drains (when denied)
  - `reset_at` = time when the queue drains to zero
  - `request_count` = `floor(queue_size)`

## Key Extraction Guidance

- Prefer stable identifiers (user or API key) over IP addresses.
- If you must use IP, normalize via trusted proxy headers and document the source.
- When using `RateLimitMiddleware`, pass a custom `key_extractor` to control isolation.

## Decorator Options

The `rate_limit` decorator accepts:

- `key`: a kwarg name to extract or a static key string.
- `key_func`: optional callable for deriving keys from args/kwargs.
- `algorithm`: override the default `token_bucket`.

## HTTP Headers

The middleware and dependency map results to headers. By default, only the
legacy `X-RateLimit-*` headers are emitted. Configure `header_style` to switch
to IETF-style `RateLimit-*` headers or emit both.

`header_style` accepts `"x"`, `"standard"`, or `"both"`.

`X-RateLimit-*` (default):

- `X-RateLimit-Limit` = `limit`
- `X-RateLimit-Remaining` = `remaining`
- `Retry-After` = `retry_after` (when set)
- `X-RateLimit-Reset` = `ceil(reset_at)` (Unix seconds)

`RateLimit-*` (standard):

- `RateLimit-Limit` = `limit`
- `RateLimit-Remaining` = `remaining`
- `Retry-After` = `retry_after` (when set)
- `RateLimit-Reset` = `ceil(reset_at)` (Unix seconds)

## Failure Policy (Integrations)

The failure policy applies when an integration's backend check raises
`RateLimitBackendUnavailableError`.

- `fail_closed` (default) returns HTTP 503 in ASGI middleware or raises an
  `HTTPException` with status 503 in the FastAPI dependency.
- `fail_open` lets the request proceed without adding rate-limit headers.
  The FastAPI dependency returns an allowed `RateLimitResult` with
  `remaining` set to the configured limit. Redis did not report that capacity.

`RateLimitBackendConfigurationError` propagates to the application in both
modes. See the [Error Model](#error-model) for how the Redis backends classify
authentication, authorization, response, connectivity, and capacity failures.
Direct backend calls raise exceptions for the caller to handle. Shutdown
errors can also propagate from an explicit `close()` call; the integration
failure policy applies to request checks, not shutdown.

## Observability Hook

`RateLimitMiddleware` and `RateLimitDependency` accept a synchronous
`event_hook` that receives a `RateLimitEvent` after an allowed or denied
backend result (`kind="check"`). If a check raises
`RateLimitBackendUnavailableError`, the integrations emit a distinct
`backend_unavailable` event before applying `failure_mode`. Use the
unavailable outcome to measure bypasses and outage responses separately from
quota decisions. Configuration errors propagate without emitting an outage
event.

`RateLimitEvent` fields for the two event kinds:

| Field | `check` | `backend_unavailable` |
| --- | --- | --- |
| `kind` | `"check"` | `"backend_unavailable"` |
| `allowed` | Backend decision | `failure_mode == "fail_open"` |
| `remaining` | Backend capacity | `0` placeholder for unknown capacity |
| `retry_after` | Backend guidance when denied | `None` |
| `latency_ms` | Elapsed backend-call time | Elapsed failed-call time |
| `failure_mode` | `None` | Configured failure mode |
| `exception_type` | `None` | Class name of the library exception caught by the integration |

`kind`, `failure_mode`, and `exception_type` are keyword-only fields with
defaults, so existing positional construction of `RateLimitEvent` is
unchanged. Hooks that serialize the dataclass see three additional keys.
Consumers that count quota decisions should filter on `kind == "check"`.

For a `fail_open` FastAPI outage, the dependency result supplied to the
endpoint has `remaining` set to the configured limit, while the outage event
uses `remaining=0` as the unknown-capacity placeholder.

`event_hook_failure` controls callback failures for ordinary `check` events.
The default `raise` propagates the callback exception. `log` records it and
continues. For `backend_unavailable` events, ordinary callback exceptions
always produce a fixed error log without a traceback, and the integration
continues with the configured failure mode. Configure `event_hook` to receive
outage events. Configuration errors propagate without emitting an outage
event.

## Error Model

- `RateLimitExceeded` is raised by the `rate_limit` decorator when a check
  denies the request.
- `RateLimitBackendConfigurationError` and `RateLimitBackendUnavailableError`
  are sibling subclasses of `RateLimitBackendError`. A caller can catch the
  base class to handle either.
- `ValueError` is raised for invalid `RateLimitConfig` limits or periods.

The following rules apply to Redis client failures translated by
`RedisBackend` and `SyncRedisBackend`. Recognized configuration failures
take precedence over the generic connection and response rules, including
when the client wraps the original failure. Connection saturation (the
server `max number of clients reached` reply and local pool exhaustion,
whether typed `MaxConnectionsError` or by pool message) is temporary
availability: it raises `RateLimitBackendUnavailableError` and follows the
configured failure policy.

| Redis failure | Backend exception |
| --- | --- |
| Authentication failures (`AuthenticationError`, `AuthenticationWrongNumberOfArgsError`) and authorization failures (`AuthorizationError`, `NoPermissionError`) | `RateLimitBackendConfigurationError` |
| Invalid Redis client data (`DataError`), cross-slot requests (`ClusterCrossSlotError` or a `CROSSSLOT` reply), incompatible key types (`WRONGTYPE`), recognized Lua compilation or execution errors (unless the reply embeds a known outage code such as `READONLY`, `OOM`, or `MISCONF`, which remains unavailable), and deterministic command replies (`unknown command`, `wrong number of arguments`, `syntax error`) | `RateLimitBackendConfigurationError` |
| Recognized client configuration failures, such as an invalid RESP protocol, a missing TLS CA or client certificate file, an invalid SSL requirements flag, a TLS certificate verification, hostname verification, or client certificate rejection, TLS protocol mismatches (`WRONG_VERSION_NUMBER`, `RECORD_LAYER_FAILURE`), or malformed certificate or key loading (`NO_CERTIFICATE_OR_CRL_FOUND`, `PEM_LIB`, `KEY_VALUES_MISMATCH`) | `RateLimitBackendConfigurationError` |
| Remaining Redis `ConnectionError` and `TimeoutError` instances, including `BusyLoadingError` while Redis is loading, the server `max number of clients reached` reply, and local pool exhaustion (`MaxConnectionsError`, `Too many connections`, `No connection available.`) | `RateLimitBackendUnavailableError` |
| `ReadOnlyError`, `ClusterError` (including `ClusterDownError` and `MasterDownError`), `TryAgainError`, `OutOfMemoryError`, `AskError` (including `MovedError`), and `BUSY`, `MISCONF`, or `NOREPLICAS` replies | `RateLimitBackendUnavailableError` |
| A second `NoScriptError` from the same check's `EVALSHA` retry | `RateLimitBackendUnavailableError` |
| `SlotNotCoveredError` | `RateLimitBackendUnavailableError` |
| Other `RedisClusterException` instances without a direct explicit Redis `ConnectionError` or `TimeoutError` cause | `RateLimitBackendConfigurationError` |
| The unchained Redis Cluster unreachable reply ending `one reachable node: None` | `RateLimitBackendUnavailableError` |
| Remaining `RedisError` instances, including unrecognized `ResponseError` replies | `RateLimitBackendUnavailableError` |

An uncovered Redis Cluster slot or exhaustion of cluster command retries
raises `RateLimitBackendUnavailableError`. Other Redis Cluster client
exceptions raise `RateLimitBackendConfigurationError`, unless the client
explicitly chains a Redis connection or timeout error as its direct cause.
In that case, the wrapped error determines the classification using the rules
above; implicit exception context on a cluster exception is not inspected.
The specific unchained redis-py 5.0.x reply ending `one reachable node: None`
raises `RateLimitBackendUnavailableError`.

On the first `NoScriptError` from `EVALSHA`, the backend reloads its Lua
scripts and retries `EVALSHA` once. If the retry also returns `NOSCRIPT`, the
backend raises `RateLimitBackendUnavailableError` and the configured failure
policy applies. Other reload or retry errors follow the classification above.
Backend validation can also raise `RateLimitBackendConfigurationError`
directly, for example when an algorithm is unsupported or a key required to
have a Redis Cluster hash tag lacks one.

Translated failures use a fixed public message in the form
`Failed to <operation>. <reason>`, preserve the original outer Redis exception
as `__cause__`, and omit client exception details from the public message.
The classifier also applies when `close()` delegates to a Redis client's
close method and that method raises a Redis client exception covered above.
`RedisBackend.close()` closes clients created from a URL; injected clients
remain caller-owned. `SyncRedisBackend.close()` delegates to the supplied
client's `close()` method when present. Shutdown errors propagate to the
caller after translation.

If shutdown also fails during failed initialization cleanup, the
initialization error is raised with a cleanup note. The sanitization guarantee
is limited to translated public messages and the new telemetry paths; chained
tracebacks, unrelated secondary cleanup exceptions, and application logging
can still expose original exception details. Client construction performed
before injection is outside the backend error model. Unrelated Python
exceptions can still propagate from backend calls.
