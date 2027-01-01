"""Multi-instance consistency benchmark scenario."""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass

from benchmarks.formatter import BenchmarkFormatter
from benchmarks.runner import BenchmarkRunner, run_worker_pool
from rate_limit_patterns.backend.redis import RedisBackend
from rate_limit_patterns.models import AlgorithmType, RateLimitConfig

ALGORITHMS: tuple[AlgorithmType, ...] = (
    "token_bucket",
    "sliding_window",
    "leaky_bucket",
)
INSTANCE_COUNT = 2
REQUESTS_PER_INSTANCE = 100
LIMIT = 100
PERIOD = 60


@dataclass(frozen=True, slots=True)
class MultiInstanceResult:
    """Multi-instance benchmark results for a single algorithm."""

    algorithm: str
    instance_count: int
    requests_per_instance: int
    total_accepted: int
    limit: int
    exact_match: bool


async def _run_instance(
    backend: RedisBackend,
    key: str,
    config: RateLimitConfig,
    requests: int,
    now: float,
) -> int:
    allowed = 0

    async def check(_: int) -> None:
        nonlocal allowed
        result = await backend.check_and_increment(key, config, now=now)
        if result.allowed:
            allowed += 1

    worker_count = min(requests, 50)
    if worker_count <= 0:
        return 0
    await run_worker_pool(range(requests), check, max_workers=worker_count)
    return allowed


async def _benchmark_algorithm(algorithm: AlgorithmType, redis_url: str) -> MultiInstanceResult:
    # A fresh prefix keeps state left by an interrupted run out of the exact count.
    key_prefix = f"bench:{uuid.uuid4().hex}:"
    backend1 = RedisBackend(url=redis_url, key_prefix=key_prefix)
    backend2 = RedisBackend(url=redis_url, key_prefix=key_prefix)
    key = f"multi:{algorithm}"

    async with AsyncExitStack() as stack:
        stack.push_async_callback(backend2.close)
        stack.push_async_callback(backend1.close)
        await backend1.initialize()
        await backend2.initialize()
        stack.push_async_callback(backend1.reset, key)

        config = RateLimitConfig(
            algorithm=algorithm,
            limit=LIMIT,
            period=PERIOD,
            burst_size=LIMIT,
        )
        accepted = [0, 0]
        # Freeze time so refill during a slow run cannot admit extra requests.
        now = time.time()

        async def run_instance(item: tuple[int, RedisBackend]) -> None:
            index, backend = item
            accepted[index] = await _run_instance(backend, key, config, REQUESTS_PER_INSTANCE, now)

        await run_worker_pool(
            ((0, backend1), (1, backend2)),
            run_instance,
            max_workers=2,
        )
        total_accepted = accepted[0] + accepted[1]

    return MultiInstanceResult(
        algorithm=algorithm,
        instance_count=INSTANCE_COUNT,
        requests_per_instance=REQUESTS_PER_INSTANCE,
        total_accepted=total_accepted,
        limit=LIMIT,
        exact_match=total_accepted == LIMIT,
    )


async def main() -> None:
    """Run multi-instance benchmarks for all algorithms."""
    redis_url = os.getenv("REDIS_URL")
    if not redis_url:
        print("REDIS_URL not set; skipping multi-instance benchmark.")
        return

    runner = BenchmarkRunner(warmup_iterations=0)
    results = [await _benchmark_algorithm(algorithm, redis_url) for algorithm in ALGORITHMS]

    payload = {
        "scenario": "multi_instance",
        "config": {"limit": LIMIT, "period": PERIOD},
        "instance_count": INSTANCE_COUNT,
        "requests_per_instance": REQUESTS_PER_INSTANCE,
        "results": [asdict(result) for result in results],
    }
    output_path = runner.write_json("multi_instance", payload)
    print(f"Wrote multi-instance results to {output_path}")

    # Format and print human-readable output
    if "--no-format" not in sys.argv:
        formatter = BenchmarkFormatter(use_colors=True)
        formatted_output = formatter.format(output_path)
        if formatted_output:
            print("\n" + formatted_output)

    if not all(result.exact_match for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
