from __future__ import annotations

import warnings
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from benchmarks.formatter import BenchmarkFormatter, TableFormatter
from benchmarks.runner import BenchmarkRunner
from benchmarks.scenarios import multi_instance, redis_latency


def _row(algorithm="token_bucket", *, p50=0.003, p99=0.0075, peak=0.012, seconds=0.01):
    return {
        "algorithm": algorithm,
        "concurrency": 100,
        "iterations": 100,
        "p50_ms": p50,
        "p95_ms": p50,
        "p99_ms": p99,
        "max_ms": peak,
        "total_seconds": seconds,
    }


def _latency_report(rows, scenario="latency"):
    return BenchmarkFormatter(use_colors=False).format_latency_results(
        {"scenario": scenario, "results": rows}
    )


def _quota_report(*accepted):
    return BenchmarkFormatter(use_colors=False).format_multi_instance_results(
        {
            "config": {"limit": 100, "period": 60},
            "instance_count": 2,
            "requests_per_instance": 100,
            "results": [
                {"algorithm": name, "total_accepted": total}
                for name, total in zip(multi_instance.ALGORITHMS, accepted, strict=False)
            ],
        }
    )


def _cells(output, algorithm):
    line = next(x for x in output.splitlines() if x.startswith("│") and algorithm in x)
    return [cell.strip() for cell in line.strip("│").split("│")]


def _quota_backend(allowed):
    return MagicMock(
        initialize=AsyncMock(),
        check_and_increment=AsyncMock(side_effect=[MagicMock(allowed=a) for a in allowed]),
        reset=AsyncMock(),
        close=AsyncMock(),
    )


def test_tied_speed_labels_rank_by_measured_throughput():
    output = _latency_report([_row("token_bucket", seconds=0.02), _row("leaky_bucket")])

    assert _cells(output, "token_bucket")[1] == _cells(output, "leaky_bucket")[1] == "Fast"
    assert output.index("│ leaky_bucket") < output.index("│ token_bucket")
    assert "Highest throughput in this run: leaky_bucket (10,000 rps)" in output
    assert "best performance" not in output


def test_tied_throughput_names_every_leader():
    output = _latency_report([_row("token_bucket"), _row("leaky_bucket")])

    assert "Highest throughput in this run: token_bucket, leaky_bucket (10,000 rps)" in output


def test_all_stable_rows_do_not_report_spikes():
    output = _latency_report([_row(), _row(), _row()])

    assert _cells(output, "token_bucket")[2] == "Stable"
    assert "Occasional Spikes" not in output
    assert "p99 stayed below 3x p50 in every row" in output


def test_one_spiking_row_sets_the_summary():
    output = _latency_report([_row(), _row(), _row(p99=0.012)])

    assert _cells(output, "token_bucket")[2] == "Occasional Spikes"
    assert "p99 reached at least 3x p50 in some rows: token_bucket" in output


@pytest.mark.parametrize(
    ("peak", "label"),
    [(0.012, "Very Consistent"), (0.018, "Consistent"), (0.3, "Variable")],
)
def test_consistency_uses_the_worst_max_to_p50_ratio(peak, label):
    output = _latency_report([_row(), _row(peak=peak)])

    assert _cells(output, "token_bucket")[3] == label


@pytest.mark.parametrize("bad_p50", [0, -0.001, float("inf"), -float("inf"), float("nan")])
def test_invalid_p50_is_unavailable_instead_of_stable(bad_p50):
    output = _latency_report([_row(), _row(p50=bad_p50)])

    assert _cells(output, "token_bucket")[2:4] == ["Unavailable", "Unavailable"]
    assert "p99 stayed below" not in output
    assert "p99 reached at least 3x" not in output


@pytest.mark.parametrize("bad_tail", [-0.001, float("inf"), -float("inf"), float("nan")])
def test_invalid_tail_metric_is_unavailable_regardless_of_row_order(bad_tail):
    for rows in (
        [_row(), _row(p99=bad_tail, peak=bad_tail)],
        [_row(p99=bad_tail, peak=bad_tail), _row()],
    ):
        output = _latency_report(rows)
        assert _cells(output, "token_bucket")[2:4] == ["Unavailable", "Unavailable"]
        assert "p99 stayed below" not in output
        assert "p99 reached at least 3x" not in output


def test_redis_report_shows_measured_p50_without_speed_labels():
    rows = [_row(p50=2.0, p99=3.0, peak=4.0)]
    output = _latency_report(rows, scenario="redis_latency")

    assert _cells(output, "Algorithm")[1] == "Mean p50"
    assert _cells(output, "token_bucket")[1] == "2.00ms"
    assert "[Very Stable]" in output
    for label in ("Speed", "Slow", "Moderate", "Fast"):
        assert label not in output


def test_local_report_describes_sequential_calls():
    output = _latency_report([_row()])

    assert "sequential in-process calls, a distinct key per call" in output
    assert "Calls  100:" in output
    assert "concurren" not in output.lower()


def test_quota_report_credits_redis_coordination():
    output = _quota_report(100, 100, 100)

    assert _cells(output, "token_bucket") == ["token_bucket", "100/200", "100", "Exact"]
    assert "Redis Lua coordination admitted exactly 100 of 200 calls" in output
    assert "not a cross-host test" in output
    for claim in ("without coordination", "Not Needed", "Distributed-Safe", "±"):
        assert claim not in output


@pytest.mark.parametrize(
    ("accepted", "result"),
    [(0, "Under limit (-100)"), (99, "Under limit (-1)"), (101, "Over limit (+1)")],
)
def test_quota_report_rejects_inexact_counts(accepted, result):
    output = _quota_report(accepted, 100, 100)

    assert _cells(output, "token_bucket")[3] == result
    assert f"token_bucket admitted {accepted}, expected exactly 100" in output
    assert "coordination admitted exactly" not in output


@pytest.mark.parametrize(
    ("first", "second", "exact"),
    [
        ([False, False], [False, False], False),
        ([True, False], [False, False], False),
        ([True, False], [True, False], True),
        ([True, True], [True, False], False),
    ],
)
async def test_multi_instance_requires_the_exact_limit(monkeypatch, first, second, exact):
    monkeypatch.setattr(multi_instance, "REQUESTS_PER_INSTANCE", 2)
    monkeypatch.setattr(multi_instance, "LIMIT", 2)
    backends = [_quota_backend(first), _quota_backend(second)]
    with patch.object(multi_instance, "RedisBackend", side_effect=backends) as factory:
        result = await multi_instance._benchmark_algorithm("token_bucket", "redis://test")

    assert result.exact_match is exact
    calls = [call for b in backends for call in b.check_and_increment.await_args_list]
    assert len({call.kwargs["now"] for call in calls}) == 1
    assert len({call.kwargs["key_prefix"] for call in factory.call_args_list}) == 1


@pytest.mark.parametrize(("accepted", "fails"), [(99, True), (100, False), (101, True)])
async def test_multi_instance_command_fails_on_mismatch(monkeypatch, tmp_path, accepted, fails):
    result = multi_instance.MultiInstanceResult(
        "token_bucket", 2, 100, accepted, 100, exact_match=accepted == 100
    )
    monkeypatch.setenv("REDIS_URL", "redis://test")
    monkeypatch.setattr("sys.argv", ["multi_instance", "--no-format"])
    monkeypatch.setattr(multi_instance, "_benchmark_algorithm", AsyncMock(return_value=result))
    monkeypatch.setattr(BenchmarkRunner, "write_json", lambda *_: tmp_path / "result.json")
    if fails:
        with pytest.raises(SystemExit) as error:
            await multi_instance.main()
        assert error.value.code == 1
    else:
        await multi_instance.main()


async def test_redis_latency_suppresses_the_deliberate_limit_warning(monkeypatch):
    backend = _quota_backend([True])
    monkeypatch.setattr(redis_latency, "CONCURRENCY_LEVELS", (1,))
    monkeypatch.setattr(redis_latency, "WARMUP_CALLS", 0)
    with (
        patch.object(redis_latency, "RedisBackend", return_value=backend),
        warnings.catch_warnings(),
    ):
        warnings.simplefilter("error", RuntimeWarning)
        await redis_latency._benchmark_algorithm(
            "sliding_window", BenchmarkRunner(warmup_iterations=0), "redis://test"
        )

    config = backend.check_and_increment.await_args.args[1]
    assert (config.limit, config.suppress_warnings) == (50_000, True)


def test_table_alignment_pads_on_the_correct_side():
    table = TableFormatter(columns=["Name", "Count"], alignments=["left", "right"])
    table.add_row(["a", "1"])

    assert "│ a    │     1 │" in table.render()
