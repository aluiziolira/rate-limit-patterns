"""Unit tests for the shared Redis error classifier."""

from __future__ import annotations

import ssl
from collections.abc import Callable
from typing import Any

import pytest
from redis._parsers.base import BaseParser
from redis.exceptions import (
    AskError,
    AuthenticationError,
    AuthenticationWrongNumberOfArgsError,
    AuthorizationError,
    BusyLoadingError,
    ClusterCrossSlotError,
    ClusterDownError,
    ClusterError,
    DataError,
    MasterDownError,
    MaxConnectionsError,
    MovedError,
    NoPermissionError,
    NoScriptError,
    OutOfMemoryError,
    ReadOnlyError,
    RedisClusterException,
    RedisError,
    ResponseError,
    SlotNotCoveredError,
    TryAgainError,
)
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
)
from redis.exceptions import (
    TimeoutError as RedisTimeoutError,
)

from rate_limit_patterns.backend._redis_shared import raise_redis_backend_error
from rate_limit_patterns.exceptions import (
    RateLimitBackendConfigurationError,
    RateLimitBackendUnavailableError,
)

C = RateLimitBackendConfigurationError
U = RateLimitBackendUnavailableError

AUTH = "Redis authentication failed."
AUTHZ = "Redis authorization failed."
PERMISSION = "Redis permission denied."
PROTOCOL = "Redis protocol configuration is invalid."
TLS_VERIFY = "Redis TLS certificate verification failed."
TLS_ALERT = "Redis TLS handshake rejected."
TLS_FILE = "Redis TLS certificate or key file could not be loaded."
TLS_CONFIG = "Redis TLS configuration is invalid."
CLUSTER = "Redis Cluster configuration or command error."
CONFIG = "Redis configuration or command error."
SCRIPT = "Redis script unavailable."
UNAVAILABLE = "Redis backend unavailable."

_SECRET = "rl-test-secret"


def _connection(message: str = f"wrapper {_SECRET}") -> RedisConnectionError:
    return RedisConnectionError(message)


def _with_cause(outer: BaseException, inner: BaseException) -> BaseException:
    outer.__cause__ = inner
    return outer


def _with_context(outer: BaseException, inner: BaseException) -> BaseException:
    outer.__context__ = inner
    return outer


def _ssl_error(reason: str | None) -> ssl.SSLError:
    error = ssl.SSLError(ssl.SSL_ERROR_SSL, _SECRET)
    error.reason = reason  # type: ignore[assignment]
    return error


def _server_limit_error() -> RedisConnectionError:
    error = BaseParser.parse_error("ERR max number of clients reached")
    assert type(error) is RedisConnectionError
    assert error.args == ("max number of clients reached",)
    return error


def _chain_error(length: int, leaf: BaseException) -> BaseException:
    root = _connection("wrapper 1 rl-test-secret")
    current = root
    for index in range(2, length):
        following = _connection(f"wrapper {index} rl-test-secret")
        current.__cause__ = following
        current = following
    current.__cause__ = leaf
    return root


def _cycle_error() -> BaseException:
    first = _connection("first rl-test-secret")
    second = _connection("second rl-test-secret")
    first.__cause__ = second
    second.__cause__ = first
    return first


def _explicit_precedence_error() -> BaseException:
    outer = _connection()
    outer.__context__ = AuthenticationError(_SECRET)
    outer.__cause__ = OSError(_SECRET)
    outer.__suppress_context__ = False
    return outer


def _suppressed_context_error() -> BaseException:
    outer = _connection()
    outer.__context__ = AuthenticationError(_SECRET)
    outer.__suppress_context__ = True
    return outer


def _cluster_with_cause(cause: BaseException) -> RedisClusterException:
    outer = RedisClusterException("cluster startup rl-test-secret")
    outer.__cause__ = cause
    return outer


def _cluster_with_implicit_context() -> RedisClusterException:
    outer = RedisClusterException("cluster command rl-test-secret")
    outer.__context__ = RedisConnectionError("socket rl-test-secret")
    outer.__suppress_context__ = False
    return outer


def _reason_case(
    case_id: str,
    factory: Callable[[], BaseException],
    expected: type[Exception],
    reason: str,
) -> Any:
    return pytest.param(factory, expected, reason, id=case_id)


CLASSIFIER_CASES = [
    _reason_case(
        "row-01-auth",
        lambda: AuthenticationError(_SECRET),
        C,
        AUTH,
    ),
    _reason_case(
        "row-02-authz",
        lambda: AuthorizationError(_SECRET),
        C,
        AUTHZ,
    ),
    _reason_case(
        "row-03-permission",
        lambda: NoPermissionError(_SECRET),
        C,
        PERMISSION,
    ),
    _reason_case(
        "row-04-cross-slot",
        lambda: ClusterCrossSlotError(_SECRET),
        C,
        CONFIG,
    ),
    _reason_case(
        "row-05-wrongtype",
        lambda: ResponseError(f"WRONGTYPE {_SECRET}"),
        C,
        CONFIG,
    ),
    _reason_case(
        "row-06-crossslot-reply",
        lambda: ResponseError(f"CROSSSLOT {_SECRET}"),
        C,
        CONFIG,
    ),
    _reason_case(
        "row-07-noperm-reply",
        lambda: ResponseError(f"NOPERM {_SECRET}"),
        C,
        PERMISSION,
    ),
    _reason_case(
        "row-08-unknown-reply",
        lambda: ResponseError(f"unrecognized reply {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-09-lua-compile",
        lambda: ResponseError(f"Error compiling script (new function): {_SECRET}"),
        C,
        CONFIG,
    ),
    _reason_case(
        "row-10-lua-source-location",
        lambda: ResponseError(
            f"user_script:1: attempt to index a nil value {_SECRET} script: abc, on @user_script:1."
        ),
        C,
        CONFIG,
    ),
    _reason_case("row-11-readonly", lambda: ReadOnlyError(_SECRET), U, UNAVAILABLE),
    _reason_case("row-12-clusterdown", lambda: ClusterDownError(_SECRET), U, UNAVAILABLE),
    _reason_case("row-13-masterdown", lambda: MasterDownError(_SECRET), U, UNAVAILABLE),
    _reason_case("row-14-tryagain", lambda: TryAgainError(_SECRET), U, UNAVAILABLE),
    _reason_case(
        "row-15-cluster-ttl",
        lambda: ClusterError(f"TTL exhausted {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case("row-16-oom", lambda: OutOfMemoryError(_SECRET), U, UNAVAILABLE),
    _reason_case("row-17-busyloading", lambda: BusyLoadingError(_SECRET), U, UNAVAILABLE),
    _reason_case(
        "row-18-capacity-typed",
        lambda: MaxConnectionsError(_SECRET),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-19-refused-implicit-context",
        lambda: _with_context(
            RedisConnectionError(f"Error 111 connecting to {_SECRET}:6379. Connection refused."),
            ConnectionRefusedError(_SECRET),
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-20-timeout",
        lambda: RedisTimeoutError(f"Timeout reading from {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-21-bare-redis-error",
        lambda: RedisError(f"generic {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-22-chain-two-hop-auth",
        lambda: _with_cause(
            _connection(),
            _with_cause(_connection("middle rl-test-secret"), AuthenticationError(_SECRET)),
        ),
        C,
        AUTH,
    ),
    _reason_case(
        "row-23-tls-verification-explicit-cause",
        lambda: _with_cause(
            _connection(),
            ssl.SSLCertVerificationError(ssl.SSL_ERROR_SSL, f"certificate verify failed {_SECRET}"),
        ),
        C,
        TLS_VERIFY,
    ),
    _reason_case(
        "row-24-protocol-either-two-or-three",
        lambda: RedisConnectionError("protocol must be either 2 or 3"),
        C,
        PROTOCOL,
    ),
    _reason_case(
        "row-25-pool-too-many-connections",
        lambda: RedisConnectionError("Too many connections"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-26-pool-no-connection-available",
        lambda: RedisConnectionError("No connection available."),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-27-server-max-clients-from-parser",
        _server_limit_error,
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-28-reply-busy",
        lambda: ResponseError(f"BUSY {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-29-reply-misconf",
        lambda: ResponseError(f"MISCONF {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-30-reply-noreplicas",
        lambda: ResponseError(f"NOREPLICAS {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-31-cluster-generic",
        lambda: RedisClusterException(_SECRET),
        C,
        CLUSTER,
    ),
    _reason_case(
        "row-32-slot-not-covered",
        lambda: SlotNotCoveredError(_SECRET),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-33-file-without-tls-traceback-negative",
        lambda: _with_context(_connection(), FileNotFoundError(_SECRET)),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-34-tls-certificate-required-context",
        lambda: _with_context(
            _connection(),
            _ssl_error("TLSV13_ALERT_CERTIFICATE_REQUIRED"),
        ),
        C,
        TLS_ALERT,
    ),
    _reason_case(
        "row-35-missing-unix-socket-negative",
        lambda: _with_context(
            RedisConnectionError(
                f"Error 2 connecting to /tmp/{_SECRET}.sock. No such file or directory."
            ),
            FileNotFoundError(_SECRET),
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "row-36-tls-bare-eof",
        lambda: _with_context(
            _connection(),
            ssl.SSLEOFError(ssl.SSL_ERROR_EOF, _SECRET),
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "access-wrong-auth-arguments",
        lambda: AuthenticationWrongNumberOfArgsError(_SECRET),
        C,
        AUTH,
    ),
    _reason_case(
        "access-wrapped-auth",
        lambda: _with_cause(_connection(), AuthenticationError(_SECRET)),
        C,
        AUTH,
    ),
    _reason_case(
        "access-wrapped-authorization",
        lambda: _with_cause(_connection(), AuthorizationError(_SECRET)),
        C,
        AUTHZ,
    ),
    _reason_case(
        "access-wrapped-permission",
        lambda: _with_cause(_connection(), NoPermissionError(_SECRET)),
        C,
        PERMISSION,
    ),
    _reason_case(
        "access-wrapped-wrong-auth-arguments",
        lambda: _with_cause(_connection(), AuthenticationWrongNumberOfArgsError(_SECRET)),
        C,
        AUTH,
    ),
    _reason_case("data-error-typed", lambda: DataError(_SECRET), C, CONFIG),
    _reason_case(
        "lua-running-script",
        lambda: ResponseError(f"Error running script abc, {_SECRET}"),
        C,
        CONFIG,
    ),
    _reason_case(
        "lua-user-script-prefix",
        lambda: ResponseError(f"user_script:1: {_SECRET}"),
        C,
        CONFIG,
    ),
    _reason_case(
        "lua-at-user-script-error-prefix",
        lambda: ResponseError(f"ERR @user_script:1: {_SECRET}"),
        C,
        CONFIG,
    ),
    _reason_case(
        "lua-location-with-at",
        lambda: ResponseError(
            f"attempt to perform arithmetic on a nil value {_SECRET} script: "
            + "a" * 40
            + ", on @user_script:1."
        ),
        C,
        CONFIG,
    ),
    _reason_case(
        "lua-location-without-at",
        lambda: ResponseError(
            f"attempt to perform arithmetic on a nil value {_SECRET} script: "
            + "b" * 40
            + ", on user_script:12."
        ),
        C,
        CONFIG,
    ),
    _reason_case(
        "reply-readonly",
        lambda: ResponseError(f"READONLY {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-clusterdown",
        lambda: ResponseError(f"CLUSTERDOWN {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-masterdown",
        lambda: ResponseError(f"MASTERDOWN {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-tryagain",
        lambda: ResponseError(f"TRYAGAIN {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case("reply-oom", lambda: ResponseError(f"OOM {_SECRET}"), U, UNAVAILABLE),
    _reason_case(
        "reply-loading",
        lambda: ResponseError(f"LOADING {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-err-readonly",
        lambda: ResponseError(f"ERR READONLY {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-err-noperm",
        lambda: ResponseError(f"ERR NOPERM {_SECRET}"),
        C,
        PERMISSION,
    ),
    _reason_case(
        "reply-negative-invalid-lua",
        lambda: ResponseError(f"invalid Lua {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-negative-wrongtypeish",
        lambda: ResponseError(f"WRONGTYPEISH {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-negative-busy-with-lua-location",
        lambda: ResponseError(f"BUSY {_SECRET} script: " + "c" * 40 + ", on @user_script:1."),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-negative-malformed-suffix-39",
        lambda: ResponseError(
            f"attempt to index nil {_SECRET} script: " + "a" * 39 + ", on @user_script:1."
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "reply-negative-malformed-suffix-uppercase",
        lambda: ResponseError(
            f"attempt to index nil {_SECRET} script: " + "A" * 40 + ", on @user_script:1."
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "redirect-ask",
        lambda: AskError(f"42 {_SECRET}:6379"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "redirect-moved",
        lambda: MovedError(f"42 {_SECRET}:6379"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "cluster-explicit-connection",
        lambda: _cluster_with_cause(RedisConnectionError(f"socket {_SECRET}")),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "cluster-explicit-timeout",
        lambda: _cluster_with_cause(RedisTimeoutError(f"timeout {_SECRET}")),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "cluster-explicit-auth",
        lambda: _cluster_with_cause(AuthenticationError(_SECRET)),
        C,
        AUTH,
    ),
    _reason_case(
        "cluster-wrapped-connection-auth",
        lambda: _cluster_with_cause(_with_cause(_connection(), AuthenticationError(_SECRET))),
        C,
        AUTH,
    ),
    _reason_case(
        "cluster-implicit-transport-only",
        _cluster_with_implicit_context,
        C,
        CLUSTER,
    ),
    _reason_case(
        "cluster-explicit-capacity",
        lambda: _cluster_with_cause(MaxConnectionsError()),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "capacity-typed-no-args",
        lambda: MaxConnectionsError(),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "capacity-typed-nested",
        lambda: _with_cause(_connection(), MaxConnectionsError()),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "capacity-server-nested",
        lambda: _with_cause(_connection(), RedisConnectionError("max number of clients reached")),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "capacity-blocking-timeout-cause",
        lambda: _with_cause(
            RedisConnectionError("No connection available."),
            RedisTimeoutError(f"timeout {_SECRET}"),
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "capacity-substring-negative",
        lambda: RedisConnectionError(f"Too many connections happened {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "capacity-punctuation-negative",
        lambda: RedisConnectionError("No connection available"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "protocol-not-integer",
        lambda: RedisConnectionError("protocol must be an integer"),
        C,
        PROTOCOL,
    ),
    _reason_case(
        "protocol-near-match-negative",
        lambda: RedisConnectionError(f"protocol must be either 2 or 4 {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "tls-verification-implicit-context",
        lambda: _with_context(
            _connection(),
            ssl.SSLCertVerificationError(ssl.SSL_ERROR_SSL, f"hostname mismatch {_SECRET}"),
        ),
        C,
        TLS_VERIFY,
    ),
    _reason_case(
        "tls-hostname-certificate-error-explicit",
        lambda: _with_cause(
            _connection(),
            ssl.CertificateError(f"hostname mismatch {_SECRET}"),
        ),
        C,
        TLS_VERIFY,
    ),
    _reason_case(
        "tls-unknown-ssl-reason",
        lambda: _with_context(_connection(), _ssl_error("SOME_UNKNOWN_REASON")),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "tls-invalid-ssl-requirements-flag",
        lambda: RedisError(f"Invalid SSL Certificate Requirements Flag: {_SECRET}"),
        C,
        TLS_CONFIG,
    ),
    _reason_case(
        "tls-invalid-ssl-requirements-not-plain-redis-error",
        lambda: ResponseError(f"Invalid SSL Certificate Requirements Flag: {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "tls-invalid-ssl-requirements-extra-args",
        lambda: RedisError(f"Invalid SSL Certificate Requirements Flag: {_SECRET}", "extra"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "chain-explicit-reset",
        lambda: _with_cause(_connection(), ConnectionResetError(_SECRET)),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "chain-unrelated-value-error",
        lambda: _with_cause(_connection(), ValueError(_SECRET)),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "chain-suppressed-context",
        _suppressed_context_error,
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "chain-explicit-cause-precedence-over-auth-context",
        _explicit_precedence_error,
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "chain-cycle",
        _cycle_error,
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "chain-sensitive-leaf-at-16-object-boundary",
        lambda: _chain_error(16, AuthenticationError(_SECRET)),
        C,
        AUTH,
    ),
    _reason_case(
        "chain-sensitive-leaf-beyond-16-object-boundary",
        lambda: _chain_error(17, AuthenticationError(_SECRET)),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "cluster-unreachable-none",
        lambda: RedisClusterException(
            "Redis Cluster cannot be connected. Please provide at least one reachable node: None"
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "lua-embedded-readonly-dash",
        lambda: ResponseError(
            "Error running script (call to f_61636018f4e6b5817b89791bbed242f93fa089e3): "
            "@user_script:1: -READONLY You can't write against a read only replica."
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "lua-embedded-oom-location",
        lambda: ResponseError(
            "Error running script (call to f_61636018f4e6b5817b89791bbed242f93fa089e3): "
            "@user_script:1: OOM command not allowed when flagged"
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "lua-embedded-misconf-dash",
        lambda: ResponseError(
            "Error running script (call to f_61636018f4e6b5817b89791bbed242f93fa089e3): "
            "@user_script:1: -MISCONF RDB cant persist."
        ),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "lua-embedded-wrongtype-location",
        lambda: ResponseError(
            "Error running script (call to f_61636018f4e6b5817b89791bbed242f93fa089e3): "
            "@user_script:1: WRONGTYPE Operation against a key holding the wrong kind of value"
        ),
        C,
        CONFIG,
    ),
    _reason_case(
        "command-unknown",
        lambda: ResponseError(f"unknown command 'EVALSHA', with args beginning with: {_SECRET}"),
        C,
        CONFIG,
    ),
    _reason_case(
        "command-wrong-number-of-arguments",
        lambda: ResponseError("wrong number of arguments for 'evalsha' command"),
        C,
        CONFIG,
    ),
    _reason_case(
        "command-syntax-error",
        lambda: ResponseError("syntax error"),
        C,
        CONFIG,
    ),
    _reason_case(
        "non-lua-embedded-wrongtype-ignored",
        lambda: ResponseError(f"ERR custom failure -WRONGTYPE {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "non-lua-embedded-noperm-ignored",
        lambda: ResponseError(f"ERR custom failure -NOPERM {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "non-lua-command-error-with-embedded-readonly",
        lambda: ResponseError(f"unknown command 'FOO' -READONLY {_SECRET}"),
        C,
        CONFIG,
    ),
    _reason_case(
        "non-lua-embedded-oom-stays-unavailable",
        lambda: ResponseError(f"ERR custom failure -OOM {_SECRET}"),
        U,
        UNAVAILABLE,
    ),
    _reason_case(
        "noscript-terminal",
        lambda: NoScriptError(_SECRET),
        U,
        SCRIPT,
    ),
]

for _reason in sorted(
    {
        "SSLV3_ALERT_BAD_CERTIFICATE",
        "SSLV3_ALERT_CERTIFICATE_EXPIRED",
        "SSLV3_ALERT_CERTIFICATE_REVOKED",
        "SSLV3_ALERT_CERTIFICATE_UNKNOWN",
        "SSLV3_ALERT_HANDSHAKE_FAILURE",
        "SSLV3_ALERT_UNSUPPORTED_CERTIFICATE",
        "TLSV1_ALERT_UNKNOWN_CA",
        "TLSV13_ALERT_CERTIFICATE_REQUIRED",
        "WRONG_VERSION_NUMBER",
        "RECORD_LAYER_FAILURE",
    }
):
    CLASSIFIER_CASES.append(
        _reason_case(
            f"tls-reason-{_reason}",
            lambda reason=_reason: _with_cause(_connection(), _ssl_error(reason)),
            C,
            TLS_ALERT,
        )
    )

for _reason in sorted(
    {
        "NO_CERTIFICATE_OR_CRL_FOUND",
        "PEM_LIB",
        "KEY_VALUES_MISMATCH",
    }
):
    CLASSIFIER_CASES.append(
        _reason_case(
            f"tls-load-reason-{_reason}",
            lambda reason=_reason: _with_cause(_connection(), _ssl_error(reason)),
            C,
            TLS_FILE,
        )
    )


def _exception_links(exc: BaseException) -> list[tuple[int, int | None, int | None]]:
    links: list[tuple[int, int | None, int | None]] = []
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        cause = current.__cause__
        context = current.__context__
        links.append(
            (
                id(current),
                id(cause) if cause is not None else None,
                id(context) if context is not None else None,
            )
        )
        if cause is not None:
            pending.append(cause)
        if context is not None:
            pending.append(context)
    return sorted(links)


@pytest.mark.parametrize(("make_error", "expected", "reason"), CLASSIFIER_CASES)
def test_redis_error_classifier(
    make_error: Callable[[], BaseException],
    expected: type[Exception],
    reason: str,
) -> None:
    """Classify Redis failures with fixed reasons and preserved cause chains."""
    error = make_error()
    links_before = _exception_links(error)

    with pytest.raises(expected) as caught:
        raise_redis_backend_error(error, operation="execute Redis EVALSHA")

    assert type(caught.value) is expected
    assert caught.value.__cause__ is error
    assert str(caught.value) == f"Failed to execute Redis EVALSHA. {reason}"
    assert _SECRET not in str(caught.value)
    assert _exception_links(error) == links_before
