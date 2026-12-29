"""Integration tests for FastAPI dependency."""

from __future__ import annotations

import logging
import ssl
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import (
    AuthenticationError,
    ClusterDownError,
    MaxConnectionsError,
    NoScriptError,
    ReadOnlyError,
    ResponseError,
)
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
)

from rate_limit_patterns.backend.local import LocalBackend
from rate_limit_patterns.backend.redis import RedisBackend
from rate_limit_patterns.exceptions import (
    RateLimitBackendConfigurationError,
    RateLimitBackendUnavailableError,
)
from rate_limit_patterns.middleware.fastapi import RateLimitDependency
from rate_limit_patterns.models import RateLimitConfig, RateLimitEvent


def _wrapped_auth_error() -> RedisConnectionError:
    outer = RedisConnectionError("wrapper rl-test-secret")
    outer.__cause__ = AuthenticationError("rl-test-secret")
    return outer


def _redis_config() -> RateLimitConfig:
    return RateLimitConfig(
        algorithm="token_bucket",
        limit=3,
        period=60,
        burst_size=3,
        cleanup_interval=0,
    )


def _assert_outage_event(event: RateLimitEvent, failure_mode: str) -> None:
    assert event.kind == "backend_unavailable"
    assert event.algorithm == "token_bucket"
    assert event.backend_type == "RedisBackend"
    assert event.latency_ms >= 0
    assert event.failure_mode == failure_mode
    assert event.allowed is (failure_mode == "fail_open")
    assert event.remaining == 0
    assert event.retry_after is None
    assert event.exception_type == "RateLimitBackendUnavailableError"
    assert "rl-test-secret" not in str(event)


def _assert_no_quota_headers(response: Any) -> None:
    for name in response.headers:
        assert not name.lower().startswith(("ratelimit-", "x-ratelimit-"))


class TestFastAPIDependency:
    """Tests for FastAPI rate limit dependency."""

    class _FailingBackend:
        async def check_and_increment(self, *_args, **_kwargs):
            raise RateLimitBackendUnavailableError("down")

    @pytest.fixture
    def app(self) -> FastAPI:
        """Create test FastAPI app."""
        app = FastAPI()
        backend = LocalBackend()
        config = RateLimitConfig(
            algorithm="token_bucket",
            limit=3,
            period=60,
            burst_size=3,
            cleanup_interval=0,
        )

        rate_limit = RateLimitDependency(
            backend=backend,
            config=config,
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        return app

    def test_dependency_injection_works(self, app: FastAPI) -> None:
        """Dependency injects rate limit result."""
        client = TestClient(app)

        response = client.get("/limited")
        assert response.status_code == 200
        assert "remaining" in response.json()
        assert "X-RateLimit-Limit" in response.headers
        assert "X-RateLimit-Remaining" in response.headers
        assert "X-RateLimit-Reset" in response.headers

    def test_standard_header_style_for_200_and_429(self) -> None:
        """Standard RateLimit headers are emitted when configured."""
        app = FastAPI()
        backend = LocalBackend()
        config = RateLimitConfig(
            algorithm="token_bucket",
            limit=1,
            period=60,
            burst_size=1,
            cleanup_interval=0,
        )

        rate_limit = RateLimitDependency(
            backend=backend,
            config=config,
            header_style="standard",
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        client = TestClient(app)

        ok_response = client.get("/limited")
        assert ok_response.status_code == 200
        assert "RateLimit-Limit" in ok_response.headers
        assert "RateLimit-Remaining" in ok_response.headers
        assert "RateLimit-Reset" in ok_response.headers
        assert "X-RateLimit-Limit" not in ok_response.headers

        denied_response = client.get("/limited")
        assert denied_response.status_code == 429
        assert "RateLimit-Limit" in denied_response.headers
        assert "RateLimit-Remaining" in denied_response.headers
        assert "RateLimit-Reset" in denied_response.headers
        assert "X-RateLimit-Limit" not in denied_response.headers

    def test_returns_429_when_exceeded(self, app: FastAPI) -> None:
        """Returns 429 when limit exceeded."""
        client = TestClient(app)

        for _ in range(3):
            client.get("/limited")

        response = client.get("/limited")
        assert response.status_code == 429
        assert "Retry-After" in response.headers
        assert "X-RateLimit-Limit" in response.headers
        assert "X-RateLimit-Remaining" in response.headers
        assert "X-RateLimit-Reset" in response.headers

    def test_event_hook_emits_allowed_and_denied(self) -> None:
        """Event hook fires for allowed and denied checks."""
        app = FastAPI()
        backend = LocalBackend()
        config = RateLimitConfig(
            algorithm="token_bucket",
            limit=1,
            period=60,
            burst_size=1,
            cleanup_interval=0,
        )
        events = []

        def hook(event):
            events.append(event)

        rate_limit = RateLimitDependency(
            backend=backend,
            config=config,
            event_hook=hook,
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        client = TestClient(app)
        client.get("/limited")
        assert len(events) == 1
        client.get("/limited")

        assert len(events) == 2
        assert events[0].allowed is True
        assert events[1].allowed is False
        assert events[0].backend_type == "LocalBackend"
        for event in events:
            assert event.kind == "check"
            assert event.failure_mode is None
            assert event.exception_type is None

    def test_event_hook_failure_logged(self) -> None:
        """Event hook failures can be logged without breaking requests."""
        app = FastAPI()
        backend = LocalBackend()
        config = RateLimitConfig(
            algorithm="token_bucket",
            limit=1,
            period=60,
            burst_size=1,
            cleanup_interval=0,
        )

        def failing_hook(_event):
            raise RuntimeError("boom")

        rate_limit = RateLimitDependency(
            backend=backend,
            config=config,
            event_hook=failing_hook,
            event_hook_failure="log",
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        client = TestClient(app)
        response = client.get("/limited")

        assert response.status_code == 200

    def test_event_hook_failure_raise_bubbles(self) -> None:
        """Event hook failures propagate when configured to raise."""
        app = FastAPI()
        backend = LocalBackend()
        config = RateLimitConfig(
            algorithm="token_bucket",
            limit=1,
            period=60,
            burst_size=1,
            cleanup_interval=0,
        )

        def failing_hook(_event):
            raise RuntimeError("boom")

        rate_limit = RateLimitDependency(
            backend=backend,
            config=config,
            event_hook=failing_hook,
            event_hook_failure="raise",
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        client = TestClient(app, raise_server_exceptions=False)
        response = client.get("/limited")

        assert response.status_code == 500

    def test_fail_closed_returns_503(self) -> None:
        """fail_closed returns 503 on backend errors."""
        app = FastAPI()
        events: list[RateLimitEvent] = []
        backend = self._FailingBackend()
        config = RateLimitConfig(
            algorithm="token_bucket",
            limit=3,
            period=60,
            burst_size=3,
        )

        rate_limit = RateLimitDependency(
            backend=backend,
            config=config,
            failure_mode="fail_closed",
            event_hook=events.append,
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        client = TestClient(app)
        response = client.get("/limited")

        assert response.status_code == 503
        _assert_no_quota_headers(response)
        assert len(events) == 1
        event = events[0]
        assert event.algorithm == "token_bucket"
        assert event.backend_type == "_FailingBackend"
        assert event.latency_ms >= 0
        assert event.kind == "backend_unavailable"
        assert event.failure_mode == "fail_closed"
        assert event.allowed is False
        assert event.remaining == 0
        assert event.retry_after is None
        assert event.exception_type == "RateLimitBackendUnavailableError"

    def test_fail_open_allows_request(self) -> None:
        """fail_open allows requests when backend is unavailable."""
        app = FastAPI()
        events: list[RateLimitEvent] = []
        seen_before_handler: list[int] = []
        backend = self._FailingBackend()
        config = RateLimitConfig(
            algorithm="token_bucket",
            limit=3,
            period=60,
            burst_size=3,
        )

        rate_limit = RateLimitDependency(
            backend=backend,
            config=config,
            failure_mode="fail_open",
            event_hook=events.append,
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            seen_before_handler.append(len(events))
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        client = TestClient(app)
        response = client.get("/limited")

        assert response.status_code == 200
        assert response.json()["remaining"] == 3
        assert seen_before_handler == [1]
        _assert_no_quota_headers(response)
        assert len(events) == 1
        event = events[0]
        assert event.algorithm == "token_bucket"
        assert event.backend_type == "_FailingBackend"
        assert event.latency_ms >= 0
        assert event.kind == "backend_unavailable"
        assert event.failure_mode == "fail_open"
        assert event.allowed is True
        assert event.remaining == 0
        assert event.retry_after is None
        assert event.exception_type == "RateLimitBackendUnavailableError"

    @pytest.mark.parametrize("failure_mode", ["fail_open", "fail_closed"])
    @pytest.mark.parametrize(
        "make_error",
        [
            pytest.param(
                lambda: ResponseError("WRONGTYPE rl-test-secret"),
                id="wrongtype",
            ),
            pytest.param(_wrapped_auth_error, id="wrapped-auth"),
        ],
    )
    def test_redis_configuration_error_propagates(
        self,
        failure_mode: str,
        make_error: Callable[[], BaseException],
    ) -> None:
        def build_app(
            error: BaseException,
        ) -> tuple[FastAPI, list[bool], list[RateLimitEvent], MagicMock]:
            invocations: list[bool] = []
            events: list[RateLimitEvent] = []
            app = FastAPI()
            redis_client = MagicMock()
            redis_client.evalsha = AsyncMock(side_effect=error)
            redis_client.script_load = AsyncMock(return_value="sha")
            backend = RedisBackend(client=redis_client)
            backend._script_shas = {"token_bucket": "stale_sha"}
            rate_limit = RateLimitDependency(
                backend=backend,
                config=_redis_config(),
                key_extractor=lambda request: "user",
                failure_mode=failure_mode,
                event_hook=events.append,
            )

            @app.get("/limited")
            async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
                invocations.append(True)
                return {"status": "ok", "remaining": rate_limit_result.remaining}

            return app, invocations, events, redis_client

        error = make_error()
        app, invocations, events, redis_client = build_app(error)
        with pytest.raises(RateLimitBackendConfigurationError) as caught:
            TestClient(app).get("/limited")
        assert type(caught.value) is RateLimitBackendConfigurationError
        assert caught.value.__cause__ is error
        assert invocations == []
        assert events == []
        assert redis_client.evalsha.await_count == 1
        assert "rl-test-secret" not in str(caught.value)

        error = make_error()
        app, invocations, events, redis_client = build_app(error)
        response = TestClient(app, raise_server_exceptions=False).get("/limited")
        assert response.status_code == 500
        assert invocations == []
        assert events == []
        assert redis_client.evalsha.await_count == 1
        assert "rl-test-secret" not in response.text

    @pytest.mark.parametrize(
        "case_id",
        [
            "init-wrapped-auth",
            "invalid-protocol",
            "missing-ca",
            "tls-verification",
            "mtls",
        ],
    )
    def test_redis_connection_configuration_propagates_under_fail_open(
        self,
        case_id: str,
        tmp_path: Path,
    ) -> None:
        events: list[RateLimitEvent] = []
        invocations: list[bool] = []
        injected_error: BaseException | None = None
        app = FastAPI()

        config = _redis_config()
        redis_client = MagicMock()
        redis_client.script_load = AsyncMock(return_value="sha")
        redis_client.evalsha = AsyncMock(return_value=[1, 2, 0, 1700000000, 1])
        redis_client.aclose = AsyncMock()

        if case_id == "init-wrapped-auth":
            injected_error = _wrapped_auth_error()
            redis_client.script_load = AsyncMock(side_effect=injected_error)
            backend = RedisBackend(client=redis_client)
        elif case_id == "invalid-protocol":
            backend = RedisBackend(url="redis://127.0.0.1:1/0?protocol=4")
        elif case_id == "missing-ca":
            missing_ca = tmp_path / "rl-test-secret-ca.pem"
            query = urlencode({"ssl_ca_certs": str(missing_ca)})
            backend = RedisBackend(url=f"rediss://127.0.0.1:1/0?{query}")
        else:
            if case_id == "tls-verification":
                injected_error = RedisConnectionError("wrapper rl-test-secret")
                injected_error.__context__ = ssl.SSLCertVerificationError(
                    ssl.SSL_ERROR_SSL, "rl-test-secret"
                )
            elif case_id == "mtls":
                injected_error = RedisConnectionError("wrapper rl-test-secret")
                ssl_error = ssl.SSLError(ssl.SSL_ERROR_SSL, "rl-test-secret")
                ssl_error.reason = "TLSV13_ALERT_CERTIFICATE_REQUIRED"  # type: ignore[assignment]
                injected_error.__context__ = ssl_error
            redis_client.evalsha = AsyncMock(side_effect=injected_error)
            backend = RedisBackend(client=redis_client)
            backend._script_shas = {"token_bucket": "stale_sha"}

        rate_limit = RateLimitDependency(
            backend=backend,
            config=config,
            key_extractor=lambda request: "user",
            failure_mode="fail_open",
            event_hook=events.append,
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            invocations.append(True)
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        with pytest.raises(RateLimitBackendConfigurationError) as caught:
            TestClient(app).get("/limited")

        assert type(caught.value) is RateLimitBackendConfigurationError
        assert isinstance(caught.value.__cause__, RedisConnectionError)
        if injected_error is not None:
            assert caught.value.__cause__ is injected_error
        assert invocations == []
        assert events == []
        assert "rl-test-secret" not in str(caught.value)
        if case_id in {"invalid-protocol", "missing-ca"}:
            assert backend._redis is None

    @pytest.mark.parametrize("failure_mode", ["fail_open", "fail_closed"])
    @pytest.mark.parametrize(
        "case_id",
        [
            "readonly",
            "clusterdown",
            "busy",
            "double-noscript",
            "server-max-clients",
            "pool-ordinary",
            "pool-blocking",
            "typed-capacity",
        ],
    )
    def test_redis_unavailable_applies_failure_policy(
        self,
        failure_mode: str,
        case_id: str,
    ) -> None:
        events: list[RateLimitEvent] = []
        invocations: list[bool] = []
        event_count_in_handler: list[int] = []
        app = FastAPI()

        redis_client = MagicMock()
        redis_client.script_load = AsyncMock(return_value="sha")
        if case_id == "double-noscript":
            redis_client.evalsha = AsyncMock(
                side_effect=[
                    NoScriptError("first miss"),
                    NoScriptError("rl-test-secret second miss"),
                ]
            )
            redis_client.script_load = AsyncMock(
                side_effect=["new_token", "new_window", "new_leak"]
            )
        else:
            if case_id == "readonly":
                error: BaseException = ReadOnlyError("rl-test-secret")
            elif case_id == "clusterdown":
                error = ClusterDownError("rl-test-secret")
            elif case_id == "busy":
                error = ResponseError("BUSY rl-test-secret")
            elif case_id == "server-max-clients":
                error = RedisConnectionError("wrapper rl-test-secret")
                error.__cause__ = RedisConnectionError("max number of clients reached")
            elif case_id == "pool-ordinary":
                error = RedisConnectionError("Too many connections")
            elif case_id == "pool-blocking":
                error = RedisConnectionError("No connection available.")
            else:
                error = MaxConnectionsError()
            redis_client.evalsha = AsyncMock(side_effect=error)

        backend = RedisBackend(client=redis_client)
        backend._script_shas = {"token_bucket": "stale_sha"}
        rate_limit = RateLimitDependency(
            backend=backend,
            config=_redis_config(),
            key_extractor=lambda request: "user",
            failure_mode=failure_mode,
            event_hook=events.append,
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            invocations.append(True)
            event_count_in_handler.append(len(events))
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        response = TestClient(app).get("/limited")

        if failure_mode == "fail_open":
            assert response.status_code == 200
            assert response.json() == {"status": "ok", "remaining": 3}
            assert invocations == [True]
            assert event_count_in_handler == [1]
        else:
            assert response.status_code == 503
            assert response.json() == {"detail": "Rate limit backend unavailable"}
            assert invocations == []
        _assert_no_quota_headers(response)
        assert "rl-test-secret" not in response.text
        assert redis_client.evalsha.await_count == (2 if case_id == "double-noscript" else 1)
        if case_id == "double-noscript":
            assert redis_client.script_load.await_count == 3
        else:
            assert redis_client.script_load.await_count == 0
        assert len(events) == 1
        _assert_outage_event(events[0], failure_mode)
        assert events[0].remaining == 0

    def test_redis_transport_failure_passes_through_under_fail_open(self) -> None:
        events: list[RateLimitEvent] = []
        invocations: list[bool] = []
        event_count_in_handler: list[int] = []
        app = FastAPI()

        error = RedisConnectionError("refused rl-test-secret")
        error.__context__ = ConnectionRefusedError("rl-test-secret")
        redis_client = MagicMock()
        redis_client.evalsha = AsyncMock(side_effect=error)
        backend = RedisBackend(client=redis_client)
        backend._script_shas = {"token_bucket": "stale_sha"}
        rate_limit = RateLimitDependency(
            backend=backend,
            config=_redis_config(),
            key_extractor=lambda request: "user",
            failure_mode="fail_open",
            event_hook=events.append,
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            invocations.append(True)
            event_count_in_handler.append(len(events))
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        response = TestClient(app).get("/limited")

        assert response.status_code == 200
        assert response.json() == {"status": "ok", "remaining": 3}
        assert invocations == [True]
        assert event_count_in_handler == [1]
        assert len(events) == 1
        _assert_outage_event(events[0], "fail_open")
        assert redis_client.evalsha.await_count == 1

    @pytest.mark.parametrize(
        ("failure_mode", "expected_status"),
        [("fail_open", 200), ("fail_closed", 503)],
    )
    @pytest.mark.parametrize("hook_policy", ["raise", "log"])
    def test_outage_hook_failure_preserves_failure_mode(
        self,
        failure_mode: str,
        expected_status: int,
        hook_policy: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        invocations: list[bool] = []
        hook_events: list[RateLimitEvent] = []
        app = FastAPI()

        class Backend:
            async def check_and_increment(self, *_args, **_kwargs):
                cause = RuntimeError("backend-secret")
                raise RateLimitBackendUnavailableError("down") from cause

        def hook(event: RateLimitEvent) -> None:
            hook_events.append(event)
            raise RuntimeError("hook-secret")

        rate_limit = RateLimitDependency(
            backend=Backend(),
            config=_redis_config(),
            key_extractor=lambda request: "user",
            failure_mode=failure_mode,
            event_hook=hook,
            event_hook_failure=hook_policy,  # type: ignore[arg-type]
        )

        @app.get("/limited")
        async def limited_endpoint(rate_limit_result=Depends(rate_limit)):
            invocations.append(True)
            return {"status": "ok", "remaining": rate_limit_result.remaining}

        with caplog.at_level(logging.ERROR, logger="rate_limit_patterns.middleware._shared"):
            response = TestClient(app).get("/limited")

        assert response.status_code == expected_status
        if failure_mode == "fail_open":
            assert invocations == [True]
            assert response.json() == {"status": "ok", "remaining": 3}
        else:
            assert invocations == []
            assert response.json() == {"detail": "Rate limit backend unavailable"}
        assert len(hook_events) == 1
        records = [
            record
            for record in caplog.records
            if record.name == "rate_limit_patterns.middleware._shared"
        ]
        assert len(records) == 1
        assert records[0].getMessage() == (
            "Rate limit event hook failed during backend outage: RuntimeError"
        )
        assert records[0].exc_info is None
        assert "backend-secret" not in caplog.text
        assert "hook-secret" not in caplog.text
