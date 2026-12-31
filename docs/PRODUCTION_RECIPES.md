# Production Recipes

Practical deployment patterns, defaults, and anti-patterns for production-grade
rate limiting with this library.

## Key Extraction Patterns

**Per-user / API key**

- **Source**: authenticated principal ID or API key hash.
- **Key format**: `rate:user:{user_id}:window` (hash tag if Redis Cluster).
- **Notes**: avoid raw API keys in logs; hash or truncate if needed.
  - For Redis Cluster, prefer `backend.build_redis_cluster_key(...)` to ensure a stable hash tag.

**Per-organization / tenant**

- **Source**: org/tenant ID from auth token or request context.
- **Key format**: `rate:tenant:{tenant_id}:window`.
- **Notes**: use tenant-level limits for shared quotas; combine with per-user for fairness.

**Per-IP (proxy-aware)**

- **Source**: trusted proxy headers (e.g., `X-Forwarded-For`) with a validated proxy chain.
- **Key format**: `rate:ip:{client_ip}:window`.
- **Notes**: document which proxy headers are trusted; normalize IPv6 and IPv4.

## Multi-Limit Composition

Common patterns combine multiple limits for defense-in-depth:

- **Per-user + per-IP + global**: protects against credential sharing and floods.
- **Per-tenant + per-user**: enforces tenant quotas while preventing noisy neighbors.
- **Per-route + global**: protects expensive endpoints without throttling the entire API.

**Where to enforce**

- **Middleware**: best for coarse-grained or global limits shared across endpoints.
- **Application layer**: best for endpoint-specific limits or conditional checks.

## Redis Outage Playbook

Choose a failure mode for each endpoint based on what happens if Redis
cannot enforce its rate limit.

- **Authentication and security-sensitive endpoints** use `fail_closed` to
  return HTTP 503 when the rate-limit backend is unavailable.
- **Public or read-only endpoints** can use `fail_open` when the service
  can absorb traffic without the Redis limit or an independent upstream
  limit protects the endpoint. Use `fail_closed` when those requests
  still need a rate limit to protect capacity or prevent abuse.
- **Background job submission endpoints** can use `fail_open` when the
  queue enforces its own limits or backpressure.

Recognized Redis authentication, authorization, and configuration errors
propagate in both modes. See the [API Error Model](API.md#error-model)
for classification, including connection capacity saturation, which
follows the configured failure mode.

**Telemetry to capture**

- Backend-unavailable events by configured failure mode (configure
  `event_hook` to receive them). Alert on sustained bypasses in `fail_open`
  and HTTP 503s in `fail_closed`.
- Backend configuration errors, including credential and ACL failures.
- Rate-limit denials (HTTP 429) and retry-after distribution.
- Event hook failures when `event_hook` is enabled.

## Redis Operations Defaults

Start with conservative pool and timeout settings, then tune based on concurrency:

- `max_connections`: set to expected peak concurrency * per-request Redis usage.
- `socket_timeout`: 0.5s–1.0s for latency-sensitive APIs.
- `socket_connect_timeout`: 0.2s–0.5s for fast failover.
- `health_check_interval`: 30s–60s for long-lived pools.

Avoid unbounded pools; connection storms under load are a common failure mode.

## Terminology Consistency

The algorithm that stores per-request timestamps is called **Sliding Window Log**.
Avoid referring to it as a “counter” unless a counter-based variant is explicitly
introduced.

## Choosing an Algorithm (Checklist)

- **Need burst tolerance?** Use **Token Bucket**.
- **Need an exact rolling-window quota?** Use **Sliding Window Log** (note the O(N) memory cost).
- **Need a smoother rate of accepted requests?** Use **Leaky Bucket** admission control: it smooths the accepted request rate by rejecting excess bursts above capacity rather than queuing them.

See `docs/ALGORITHMS.md` for full trade-offs and implementation details.
