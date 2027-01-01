# Rate Limit Patterns

> Async and sync token bucket, leaky bucket, and sliding window log rate limiters for Python, with in-process storage and atomic Redis Lua scripts for shared quotas.

![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)
![Type Checked](https://img.shields.io/badge/type--checked-mypy-blue)
![Redis](https://img.shields.io/badge/redis-5.0+-red.svg)
![License](https://img.shields.io/badge/license-MIT-green.svg)

![Live benchmark run: in-process latency, Redis Lua latency, and shared-quota correctness](docs/assets/benchmark-proof.gif)

*Demo recording via [VHS](https://github.com/charmbracelet/vhs) ([`demo/benchmark-proof.tape`](demo/benchmark-proof.tape)). The GIF is historical for its original recording commit and environment — regenerate it with `make demo-gif` when `vhs`, Docker, and an installed `.venv` are available, and use the reproducible commands below for current measurements.*

This library provides token bucket, leaky bucket, and sliding window log algorithms with an in-process backend and a Redis Lua-backed atomic path for shared quotas.

### Core Strategies
*   **Token Bucket**: Burst-friendly average rate enforcement with `O(1)` state (ideal for public APIs).
*   **Leaky Bucket**: Admission control that models a bucket draining at a steady rate and rejects requests that would exceed capacity, without queuing them (useful for protecting downstream services).
*   **Sliding Window Log**: Exact rolling-window enforcement with `O(N)` state (ideal for strict security audits).

---

## Benchmarks

Hardcoded throughput/latency tables are intentionally omitted here. Absolute numbers vary by host, Python build, and Redis placement; commit JSON under `benchmarks/results/` is gitignored.

**Reproducible command (local latency):**

```bash
make benchmark-latency
```

That writes a timestamped `benchmarks/results/latency_*.json` artifact and prints a formatted summary. The formatter reports per-algorithm speed, stability, and consistency labels with measured throughput, plus p50, p95, p99, and max latency by call count. Actual measurements depend on the host; no throughput figures are asserted here.

Redis-backed scenarios (requires Redis):

```bash
make benchmark-redis-docker
```

The shared-quota / multi-instance scenario exercises **two Redis clients in one process** against a shared key. It passes only when exactly the shared limit is admitted, which checks Lua atomicity under concurrent callers; it does **not** measure cross-host distributed behavior.

See [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) for methodology and additional targets (`make benchmark`, `make benchmark-memory`, `make benchmark-fairness`).

---

## Problem Statement

Most home-grown rate limiters fail in two critical ways:
1.  **Race Conditions**: Naive "Read-Check-Write" patterns allow parallel requests to slip through before the counter updates.
2.  **Clock Drift**: relying on server-local time without synchronization leads to inconsistent windows across a fleet.

This project addresses check-then-act races on a shared Redis backend by running each admission decision as one Lua script (`EVALSHA`): allow/deny and the state update cannot interleave for the same key among concurrent clients sharing that Redis instance. Failover, lost state, ambiguous timeouts, and Redis Cluster behavior remain out of scope — see [Remaining Limits](#remaining-limits).

---

## Technical Decisions

### 1. Per-decision Lua atomicity
Application-level locks are a poor fit for hot-path rate limiting across processes. Instead of a separate "check then increment", Redis-backed decisions use Lua scripts (`EVALSHA`) so the allow/deny calculation and state update run as one atomic operation per key. Concurrent clients that share a Redis instance therefore cannot interleave a check and an update for that key. This does not claim correctness under failover, lost Redis state, ambiguous timeouts after a client gives up, or Redis Cluster beyond hash-tag key placement — see [Remaining Limits](#remaining-limits).

### 2. Stateless Core, Swappable Backends
The algorithmic logic is decoupled from storage. Each algorithm implements a pure function protocol: `(allowed, new_state, metadata) = compute(state, config, current_time)`.
*   **Why?** This allows us to run the *exact same* logic in memory (for unit tests or single-process apps) as we do in Redis (translated to Lua).
*   **Trade-off**: While this requires maintaining dual implementations (Python + Lua), it ensures that our local simulations (`make benchmark-local`) are mathematically equivalent to production behavior, enabling high-confidence offline testing.

### 3. Explicit Memory vs. Precision Trade-offs
We expose the cost of precision. The **Sliding Window Log** keeps an exact rolling-window quota (timestamp per request) at `O(N)` memory cost. For high-throughput endpoints that cannot afford that storage, prefer **Token Bucket** or **Leaky Bucket**, which maintain `O(1)` state (`tokens`/`queue_size` and a last-update timestamp) and trade fine-grained window exactness for bounded memory.

---

## Getting Started

### Installation

This package is not published on PyPI yet. Install directly from GitHub:

```bash
# Local backend only (no extras)
pip install "git+https://github.com/aluiziolira/rate-limit-patterns.git"

# Redis backend
pip install "rate-limit-patterns[redis] @ git+https://github.com/aluiziolira/rate-limit-patterns.git"

# Starlette/ASGI middleware
pip install "rate-limit-patterns[asgi] @ git+https://github.com/aluiziolira/rate-limit-patterns.git"

# FastAPI dependency
pip install "rate-limit-patterns[fastapi] @ git+https://github.com/aluiziolira/rate-limit-patterns.git"
```

### Minimal Local Example

Runs with the base install and no Redis:

```python
import asyncio
from rate_limit_patterns import LocalBackend, RateLimitConfig, RateLimiter

config = RateLimitConfig(algorithm="token_bucket", limit=5, period=60)


async def main():
    limiter = RateLimiter(backend=LocalBackend(), config=config)
    async with limiter:
        result = await limiter.check("user:123")
        print(f"Allowed: {result.allowed}, remaining: {result.remaining}")


if __name__ == "__main__":
    asyncio.run(main())
```

### Usage (Redis Backend)

Requires the Redis extra: `pip install "rate-limit-patterns[redis] @ git+https://github.com/aluiziolira/rate-limit-patterns.git"`.

```python
import asyncio
from rate_limit_patterns import RateLimitConfig, RateLimiter, RedisBackend

config = RateLimitConfig(algorithm="token_bucket", limit=100, period=60)


async def main():
    limiter = RateLimiter(
        backend=RedisBackend(url="redis://localhost:6379/0"),
        config=config,
    )
    async with limiter:
        result = await limiter.check("user:123")
        if result.allowed:
            print(f"Allowed! Remaining: {result.remaining}")
        else:
            print(f"Blocked! Retry in: {result.retry_after}s")


if __name__ == "__main__":
    asyncio.run(main())
```

`async with limiter:` calls `backend.initialize()` on entry and `backend.close()` on exit; call those explicitly if you manage the backend lifecycle yourself.

## Documentation

*   [**API Reference**](docs/API.md)
*   [**Algorithm Deep Dive**](docs/ALGORITHMS.md)
*   [**Architecture**](docs/ARCHITECTURE.md)
*   [**Production Recipes**](docs/PRODUCTION_RECIPES.md)
*   [**Benchmark Methodology**](docs/BENCHMARKS.md)
*   [**Changelog**](CHANGELOG.md)

## Remaining Limits

Engineering trade-offs that remain intentional:

*   **Local state is per backend instance** — `LocalBackend` / `SyncLocalBackend` instances do not share quotas, including instances in the same process.
*   **Script atomicity is per decision** — each `EVALSHA` is atomic; there is no multi-key saga across independent rate-limit keys.
*   **Out of scope** — automatic failover, reconstructing lost Redis state, resolving ambiguous responses after a timeout, and Redis Cluster operation beyond hash-tag key placement for sliding window.
