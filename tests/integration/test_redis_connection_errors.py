"""Real redis-py client regression tests for connection configuration errors."""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import urlencode

import pytest
import redis
import redis.asyncio
import redis.asyncio.connection
import redis.connection
from redis.exceptions import AuthenticationError, RedisError
from redis.exceptions import ConnectionError as RedisConnectionError

from rate_limit_patterns.backend.redis import RedisBackend
from rate_limit_patterns.backend.sync import SyncRedisBackend
from rate_limit_patterns.exceptions import (
    RateLimitBackendConfigurationError,
    RateLimitBackendUnavailableError,
)
from rate_limit_patterns.models import RateLimitConfig

_SECRET = "rl-test-secret"


def _config() -> RateLimitConfig:
    return RateLimitConfig(algorithm="token_bucket", limit=3, period=60, burst_size=3)


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)


async def _read_auth_command(reader: asyncio.StreamReader) -> bytes:
    data = b""
    while b"AUTH" not in data or b"test" not in data:
        chunk = await asyncio.wait_for(reader.read(4096), timeout=2)
        if not chunk:
            break
        data += chunk
    return data


@asynccontextmanager
async def _unix_server(reply: bytes) -> AsyncIterator[tuple[str, list[bytes], asyncio.Event]]:
    with tempfile.TemporaryDirectory(prefix="rlb-") as directory:
        path = os.path.join(directory, "redis.sock")
        received: list[bytes] = []
        handled = asyncio.Event()

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                received.append(await _read_auth_command(reader))
                writer.write(reply)
                await writer.drain()
            finally:
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()
                handled.set()

        server = await asyncio.start_unix_server(handle, path=path)
        try:
            yield path, received, handled
        finally:
            server.close()
            await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redis_unix_wrongpass_is_configuration(mode: str) -> None:
    async with _unix_server(b"-WRONGPASS rl-test-secret invalid credentials\r\n") as (
        path,
        received,
        handled,
    ):
        url = f"unix://{path}?password=test"
        if mode == "sync":
            client = redis.Redis.from_url(url)
            backend = SyncRedisBackend(client=client)
            try:
                with pytest.raises(RateLimitBackendConfigurationError) as caught:
                    await asyncio.to_thread(backend.initialize)
            finally:
                client.close()
            await asyncio.wait_for(handled.wait(), timeout=2)
            assert len(received) == 1
            assert b"AUTH" in received[0]
            assert b"test" in received[0]
            assert type(caught.value.__cause__) is AuthenticationError
        else:
            async_backend = RedisBackend(url=url)
            try:
                with pytest.raises(RateLimitBackendConfigurationError) as caught:
                    await async_backend.initialize()
            finally:
                await async_backend.close()
            await asyncio.wait_for(handled.wait(), timeout=2)
            assert len(received) == 1
            assert b"AUTH" in received[0]
            assert b"test" in received[0]
            immediate = caught.value.__cause__
            assert type(immediate) is RedisConnectionError
            assert isinstance(immediate.__cause__, AuthenticationError)

    assert str(caught.value) == "Failed to load Redis Lua scripts. Redis authentication failed."
    assert _SECRET not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redis_server_maxclients_is_configuration(mode: str) -> None:
    async with _unix_server(b"-ERR max number of clients reached\r\n") as (
        path,
        received,
        handled,
    ):
        url = f"unix://{path}?password=test"
        if mode == "sync":
            client = redis.Redis.from_url(url)
            backend = SyncRedisBackend(client=client)
            try:
                with pytest.raises(RateLimitBackendConfigurationError) as caught:
                    await asyncio.to_thread(backend.initialize)
            finally:
                client.close()
            await asyncio.wait_for(handled.wait(), timeout=2)
            assert len(received) == 1
            immediate = caught.value.__cause__
            assert type(immediate) is RedisConnectionError
            assert immediate.args == ("max number of clients reached",)
        else:
            async_backend = RedisBackend(url=url)
            try:
                with pytest.raises(RateLimitBackendConfigurationError) as caught:
                    await async_backend.initialize()
            finally:
                await async_backend.close()
            await asyncio.wait_for(handled.wait(), timeout=2)
            assert len(received) == 1
            immediate = caught.value.__cause__
            assert type(immediate) is RedisConnectionError
            inner = immediate.__cause__
            assert type(inner) is RedisConnectionError
            assert inner.args == ("max number of clients reached",)

    assert (
        str(caught.value)
        == "Failed to load Redis Lua scripts. Redis connection capacity exhausted."
    )
    assert _SECRET not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redis_initialize_classifies_invalid_protocol(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_sync_connect(self: Any) -> None:
        pytest.fail("TCP connection must not be opened for invalid protocol")

    async def fail_async_connect(self: Any) -> None:
        pytest.fail("TCP connection must not be opened for invalid protocol")

    monkeypatch.setattr(redis.connection.Connection, "_connect", fail_sync_connect)
    monkeypatch.setattr(redis.asyncio.connection.Connection, "_connect", fail_async_connect)
    url = "redis://127.0.0.1:1/0?protocol=4"

    if mode == "sync":
        client = redis.Redis.from_url(url)
        backend = SyncRedisBackend(client=client)
        try:
            with pytest.raises(RateLimitBackendConfigurationError) as caught:
                await asyncio.to_thread(backend.initialize)
        finally:
            client.close()
    else:
        async_backend = RedisBackend(url=url)
        try:
            with pytest.raises(RateLimitBackendConfigurationError) as caught:
                await async_backend.initialize()
        finally:
            await async_backend.close()
        assert async_backend._redis is None
        assert async_backend._script_shas == {}

    cause = caught.value.__cause__
    assert type(cause) is RedisConnectionError
    assert cause.args == ("protocol must be either 2 or 3",)
    assert str(caught.value) == (
        "Failed to load Redis Lua scripts. Redis protocol configuration is invalid."
    )
    assert _SECRET not in str(caught.value)


def _rediss_url(**params: str) -> str:
    query = urlencode(params)
    return f"rediss://127.0.0.1:1/0?{query}"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "tls_case",
    [
        "missing-ca",
        "missing-client-cert",
        "permission-denied",
        "verify-ca",
        "verify-hostname",
        "cert-required",
        "invalid-ssl-req-flag",
    ],
)
async def test_redis_initialize_classifies_tls_failure(
    mode: str,
    tls_case: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leaf: BaseException | None = None
    reason: str

    needs_sync_plain_socket = mode == "sync" and tls_case in {
        "missing-ca",
        "missing-client-cert",
        "permission-denied",
        "verify-ca",
        "verify-hostname",
        "cert-required",
    }
    if needs_sync_plain_socket:

        def _return_socket(self: Any) -> socket.socket:
            return socket.socket(socket.AF_INET, socket.SOCK_STREAM)

        monkeypatch.setattr(redis.connection.Connection, "_connect", _return_socket)

    if tls_case == "missing-ca":
        url = _rediss_url(ssl_ca_certs=str(tmp_path / f"{_SECRET}-missing-ca.pem"))
        expected_leaf_type: type[BaseException] = FileNotFoundError
        reason = "Redis TLS certificate or key file could not be loaded."
    elif tls_case == "missing-client-cert":
        url = _rediss_url(
            ssl_certfile=str(tmp_path / f"{_SECRET}-missing-cert.pem"),
            ssl_keyfile=str(tmp_path / f"{_SECRET}-missing-key.pem"),
        )
        expected_leaf_type = FileNotFoundError
        reason = "Redis TLS certificate or key file could not be loaded."
    elif tls_case == "permission-denied":
        url = _rediss_url(ssl_ca_certs=str(tmp_path / "ca.pem"))

        def _deny_load_verify_locations(self: Any, *args: Any, **kwargs: Any) -> None:
            raise PermissionError(_SECRET)

        monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", _deny_load_verify_locations)
        expected_leaf_type = PermissionError
        reason = "Redis TLS certificate or key file could not be loaded."
    elif tls_case in {"verify-ca", "verify-hostname"}:
        if tls_case == "verify-ca":
            leaf = ssl.SSLCertVerificationError(
                ssl.SSL_ERROR_SSL, f"certificate verify failed {_SECRET}"
            )
        else:
            leaf = ssl.SSLCertVerificationError(ssl.SSL_ERROR_SSL, f"hostname mismatch {_SECRET}")
        url = _rediss_url()
        if mode == "sync":

            def _raise_wrap_socket(self: Any, *args: Any, **kwargs: Any) -> Any:
                raise leaf

            monkeypatch.setattr(ssl.SSLContext, "wrap_socket", _raise_wrap_socket)
        else:

            async def _raise_open_connection(*args: Any, **kwargs: Any) -> Any:
                raise leaf

            monkeypatch.setattr(asyncio, "open_connection", _raise_open_connection)
        expected_leaf_type = ssl.SSLCertVerificationError
        reason = "Redis TLS certificate verification failed."
    elif tls_case == "cert-required":
        leaf = ssl.SSLError(ssl.SSL_ERROR_SSL, f"TLSV13_ALERT_CERTIFICATE_REQUIRED {_SECRET}")
        leaf.reason = "TLSV13_ALERT_CERTIFICATE_REQUIRED"  # type: ignore[assignment]
        url = _rediss_url()
        if mode == "sync":

            def _raise_wrap_socket(self: Any, *args: Any, **kwargs: Any) -> Any:
                raise leaf

            monkeypatch.setattr(ssl.SSLContext, "wrap_socket", _raise_wrap_socket)
        else:

            async def _raise_open_connection(*args: Any, **kwargs: Any) -> Any:
                raise leaf

            monkeypatch.setattr(asyncio, "open_connection", _raise_open_connection)
        expected_leaf_type = ssl.SSLError
        reason = "Redis TLS handshake rejected."
    else:
        url = _rediss_url(ssl_cert_reqs=_SECRET)
        expected_leaf_type = RedisError
        reason = "Redis TLS configuration is invalid."

    if mode == "sync":
        client = redis.Redis.from_url(url)
        backend = SyncRedisBackend(client=client)
        try:
            with pytest.raises(RateLimitBackendConfigurationError) as caught:
                await asyncio.to_thread(backend.initialize)
        finally:
            client.close()
    else:
        async_backend = RedisBackend(url=url)
        try:
            with pytest.raises(RateLimitBackendConfigurationError) as caught:
                await async_backend.initialize()
        finally:
            await async_backend.close()

    assert str(caught.value) == f"Failed to load Redis Lua scripts. {reason}"
    assert _SECRET not in str(caught.value)
    immediate = caught.value.__cause__
    assert isinstance(immediate, RedisError)
    if tls_case == "invalid-ssl-req-flag":
        assert type(immediate) is RedisError
        assert immediate.args == (f"Invalid SSL Certificate Requirements Flag: {_SECRET}",)
    else:
        assert type(immediate) is RedisConnectionError
        if leaf is not None:
            assert getattr(immediate, "__context__", None) is leaf
        else:
            chain = list(_exception_chain(immediate))
            assert any(isinstance(item, expected_leaf_type) for item in chain)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_redis_missing_unix_socket_is_unavailable(mode: str) -> None:
    with tempfile.TemporaryDirectory(prefix="rlb-") as directory:
        path = os.path.join(directory, f"{_SECRET}.sock")
        url = f"unix://{path}"
        if mode == "sync":
            client = redis.Redis.from_url(url)
            backend = SyncRedisBackend(client=client)
            try:
                with pytest.raises(RateLimitBackendUnavailableError) as caught:
                    await asyncio.to_thread(backend.initialize)
            finally:
                client.close()
        else:
            async_backend = RedisBackend(url=url)
            try:
                with pytest.raises(RateLimitBackendUnavailableError) as caught:
                    await async_backend.initialize()
            finally:
                await async_backend.close()

    assert str(caught.value) == "Failed to load Redis Lua scripts. Redis backend unavailable."
    assert _SECRET not in str(caught.value)
    chain = list(_exception_chain(caught.value))
    assert any(isinstance(item, FileNotFoundError) for item in chain)


def test_redis_tls_transport_permission_error_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def deny_plain_connect(self: Any) -> None:
        raise PermissionError(_SECRET)

    monkeypatch.setattr(redis.connection.Connection, "_connect", deny_plain_connect)
    client = redis.Redis.from_url("rediss://127.0.0.1:1/0")
    backend = SyncRedisBackend(client=client)
    try:
        with pytest.raises(RateLimitBackendUnavailableError) as caught:
            backend.initialize()
    finally:
        client.close()

    assert str(caught.value) == "Failed to load Redis Lua scripts. Redis backend unavailable."
    assert _SECRET not in str(caught.value)
    chain = list(_exception_chain(caught.value))
    assert any(isinstance(item, PermissionError) for item in chain)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("blocking", [False, True])
async def test_redis_check_classifies_local_pool_exhaustion(
    mode: str,
    blocking: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    sent_commands: list[tuple[Any, ...]] = []

    if mode == "sync":
        monkeypatch.setattr(redis.connection.Connection, "connect", lambda self: None)
        monkeypatch.setattr(redis.connection.Connection, "can_read", lambda self: False)

        def fail_send_command(self: Any, *args: Any, **kwargs: Any) -> Any:
            sent_commands.append(args)
            raise AssertionError("Redis command must not be sent")

        monkeypatch.setattr(redis.connection.Connection, "send_command", fail_send_command)
        if blocking:
            pool: Any = redis.connection.BlockingConnectionPool(
                connection_class=redis.connection.Connection,
                max_connections=1,
                timeout=0,
            )
        else:
            pool = redis.connection.ConnectionPool(
                connection_class=redis.connection.Connection,
                max_connections=1,
            )
        client: Any = None
        held = pool.get_connection()
        try:
            client = redis.Redis(connection_pool=pool)
            backend = SyncRedisBackend(client=client)
            backend._script_shas = {"token_bucket": "stale_sha"}
            with pytest.raises(RateLimitBackendConfigurationError) as caught:
                backend.check_and_increment("user:1", config)
        finally:
            pool.release(held)
            if client is not None:
                client.close()
            else:
                pool.disconnect()
    else:

        async def fail_async_send_command(self: Any, *args: Any, **kwargs: Any) -> Any:
            sent_commands.append(args)
            raise AssertionError("Redis command must not be sent")

        monkeypatch.setattr(
            redis.asyncio.connection.Connection,
            "send_command",
            fail_async_send_command,
        )
        if blocking:
            async_pool: Any = redis.asyncio.connection.BlockingConnectionPool(
                connection_class=redis.asyncio.connection.Connection,
                max_connections=1,
                timeout=0.01,
            )
        else:
            async_pool = redis.asyncio.connection.ConnectionPool(
                connection_class=redis.asyncio.connection.Connection,
                max_connections=1,
            )

        async def noop_ensure_connection(connection: Any) -> None:
            return None

        monkeypatch.setattr(async_pool, "ensure_connection", noop_ensure_connection)
        held = await async_pool.get_connection()
        try:
            async_client = redis.asyncio.Redis(connection_pool=async_pool)
            async_backend = RedisBackend(client=async_client)
            async_backend._script_shas = {"token_bucket": "stale_sha"}
            with pytest.raises(RateLimitBackendConfigurationError) as caught:
                await async_backend.check_and_increment("user:1", config)
        finally:
            await async_pool.release(held)
            await async_pool.disconnect()

    cause = caught.value.__cause__
    assert type(cause) is RedisConnectionError
    expected_message = "No connection available." if blocking else "Too many connections"
    assert cause.args == (expected_message,)
    assert str(caught.value) == (
        "Failed to execute Redis EVALSHA. Redis connection capacity exhausted."
    )
    assert _SECRET not in str(caught.value)
    assert sent_commands == []
    if mode == "async" and blocking:
        assert isinstance(cause.__cause__, asyncio.TimeoutError)
