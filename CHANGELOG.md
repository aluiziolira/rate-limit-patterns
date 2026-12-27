# Changelog

## Unreleased

### Breaking changes

Recognized Redis configuration failures, including authentication and
authorization errors, incompatible key types (`WRONGTYPE`), cross-slot
requests (`CROSSSLOT`), recognized Lua compilation or execution failures,
and identifiable client configuration failures such as an invalid RESP protocol
or TLS configuration, now raise `RateLimitBackendConfigurationError` in both
Redis backends. Connection capacity saturation (`MaxConnectionsError`, the
server reply `max number of clients reached`, and recognized local pool
exhaustion) also raises `RateLimitBackendConfigurationError` for failure-policy
purposes. Code that previously caught `RateLimitBackendUnavailableError` for
these failures must also handle `RateLimitBackendConfigurationError`. Catch
`RateLimitBackendError` when both failures should follow the same handling
path.

`RedisClusterException` and shutdown failures from delegated Redis client
`close()` calls are now translated to the public backend error types. Generic
cluster exceptions raise `RateLimitBackendConfigurationError` unless they
explicitly chain a Redis connection or timeout error; `SlotNotCoveredError`
and cluster retry exhaustion raise `RateLimitBackendUnavailableError`. The
async backend closes only owned clients and prefers `aclose()`. Shutdown
errors propagate after translation.

`RateLimitEvent` gains three keyword-only serialized fields: `kind`
(`"check"` or `"backend_unavailable"`), `failure_mode`, and `exception_type`.
Existing positional construction is unchanged. Consumers that count quota
decisions or require the previous six-field shape should filter on
`kind == "check"` or update their serialization schema. The integrations now
emit a `backend_unavailable` event before applying the configured failure
mode.
