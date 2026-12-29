"""Shared Redis command construction, result parsing, and error classification.

Helpers used by both the async ``RedisBackend`` and the synchronous
``SyncRedisBackend`` so the Lua-facing wire format and Redis error model live
in one place.
"""

from __future__ import annotations

import importlib.resources
import re
import ssl
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from rate_limit_patterns.exceptions import (
    RateLimitBackendConfigurationError,
    RateLimitBackendUnavailableError,
)
from rate_limit_patterns.models import RateLimitConfig, RateLimitResult

if TYPE_CHECKING:
    from redis.exceptions import RedisClusterException, RedisError

LUA_SCRIPTS = ("token_bucket", "sliding_window", "leaky_bucket")
REDIS_TIME_SENTINEL = -1

HASH_METRIC_FIELDS = ("tokens", "last_refill", "queue_size", "last_leak")

RedisOperation = Literal[
    "load Redis Lua scripts",
    "reload Redis Lua scripts",
    "execute Redis EVALSHA",
    "retry Redis EVALSHA after script reload",
    "reset Redis rate limit state",
    "read Redis rate limit metrics",
    "close Redis client",
]

_REDIS_PROTOCOL_ERROR_MESSAGES = frozenset(
    {
        "protocol must be either 2 or 3",
        "protocol must be an integer",
    }
)
_REDIS_TLS_REJECTION_REASONS = frozenset(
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
)
_REDIS_TLS_LOAD_REASONS = frozenset(
    {
        "NO_CERTIFICATE_OR_CRL_FOUND",
        "PEM_LIB",
        "KEY_VALUES_MISMATCH",
    }
)
_REDIS_ERROR_CHAIN_LIMIT = 16
_REDIS_INVALID_SSL_REQS_PREFIX = "Invalid SSL Certificate Requirements Flag: "
_REDIS_CLUSTER_UNREACHABLE_SUFFIX = "one reachable node: None"
_REDIS_EMBEDDED_DASH_CODE_RE = re.compile(r" -([A-Z][A-Z0-9_]*)\b")
_REDIS_SCRIPT_LOCATION_CODE_RE = re.compile(r"@?user_script:\d+: ([A-Z][A-Z0-9_]*)\b")
_REDIS_COMMAND_ERROR_PREFIXES = (
    "unknown command",
    "wrong number of arguments",
    "syntax error",
)
_REDIS_UNAVAILABLE_REPLY_CODES = frozenset(
    {
        "READONLY",
        "CLUSTERDOWN",
        "MASTERDOWN",
        "TRYAGAIN",
        "OOM",
        "LOADING",
        "BUSY",
        "MISCONF",
        "NOREPLICAS",
    }
)
_REDIS_CONFIGURATION_REPLY_CODES = frozenset({"NOPERM", "CROSSSLOT", "WRONGTYPE"})
_REDIS_LUA_ERROR_PREFIXES = (
    "Error compiling script ",
    "Error running script ",
    "user_script:",
    "@user_script:",
)
_REDIS_LUA_ERROR_LOCATION = re.compile(r" script: [0-9a-f]{40}, on @?user_script:[0-9]+\.\Z")


def _redis_access_error_reason(exc: BaseException) -> str | None:
    from redis import exceptions

    if isinstance(
        exc,
        (
            exceptions.AuthenticationError,
            exceptions.AuthenticationWrongNumberOfArgsError,
        ),
    ):
        return "Redis authentication failed."
    if isinstance(exc, exceptions.AuthorizationError):
        return "Redis authorization failed."
    if isinstance(exc, exceptions.NoPermissionError):
        return "Redis permission denied."
    return None


def _redis_error_chain(exc: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = exc
    seen: set[int] = set()
    for _ in range(_REDIS_ERROR_CHAIN_LIMIT):
        if current is None or id(current) in seen:
            return
        seen.add(id(current))
        yield current
        cause = current.__cause__
        if cause is None and not current.__suppress_context__:
            cause = current.__context__
        current = cause


def _is_redis_tls_file_error(exc: BaseException) -> bool:
    """Return True when a filesystem error originated in redis-py TLS setup.

    redis-py wraps missing or unreadable TLS cert/CA files in a plain
    ``ConnectionError`` with the same message shape as a missing Unix socket
    (and ``filename=None``), so the innermost ``redis.*connection`` frame is
    the only portable signal. Matching ``"ssl"`` in its qualname avoids
    hardcoding private redis-py helper names.
    """
    if not isinstance(exc, (FileNotFoundError, PermissionError)):
        return False

    innermost_conn_qualname: str | None = None
    tb = exc.__traceback__
    while tb is not None:
        module = tb.tb_frame.f_globals.get("__name__")
        if (
            isinstance(module, str)
            and module.startswith("redis.")
            and module.endswith("connection")
        ):
            innermost_conn_qualname = tb.tb_frame.f_code.co_qualname
        tb = tb.tb_next

    if innermost_conn_qualname is None:
        return False
    return "ssl" in innermost_conn_qualname.lower()


def _redis_connection_configuration_reason(exc: BaseException) -> str | None:
    from redis import exceptions

    for error in _redis_error_chain(exc):
        access_reason = _redis_access_error_reason(error)
        if access_reason is not None:
            return access_reason
        if isinstance(error, ssl.SSLCertVerificationError):
            return "Redis TLS certificate verification failed."
        if (
            isinstance(error, ssl.SSLError)
            and getattr(error, "reason", None) in _REDIS_TLS_LOAD_REASONS
        ):
            return "Redis TLS certificate or key file could not be loaded."
        if (
            isinstance(error, ssl.SSLError)
            and getattr(error, "reason", None) in _REDIS_TLS_REJECTION_REASONS
        ):
            return "Redis TLS handshake rejected."
        if _is_redis_tls_file_error(error):
            return "Redis TLS certificate or key file could not be loaded."
        if type(error) is exceptions.ConnectionError and len(error.args) == 1:
            message = error.args[0]
            if isinstance(message, str) and message in _REDIS_PROTOCOL_ERROR_MESSAGES:
                return "Redis protocol configuration is invalid."
    return None


def raise_redis_backend_error(
    exc: RedisError | RedisClusterException,
    *,
    operation: RedisOperation,
) -> NoReturn:
    """Translate a Redis failure with a fixed operation and diagnostic reason."""
    from redis import exceptions

    prefix = f"Failed to {operation}."

    if isinstance(exc, exceptions.SlotNotCoveredError):
        raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc

    classified: BaseException = exc
    if isinstance(exc, exceptions.RedisClusterException):
        cause = exc.__cause__
        if isinstance(cause, (exceptions.ConnectionError, exceptions.TimeoutError)):
            classified = cause
        elif str(exc).endswith(_REDIS_CLUSTER_UNREACHABLE_SUFFIX):
            raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc
        else:
            raise RateLimitBackendConfigurationError(
                f"{prefix} Redis Cluster configuration or command error."
            ) from exc

    access_reason = _redis_access_error_reason(classified)
    if access_reason is not None:
        raise RateLimitBackendConfigurationError(f"{prefix} {access_reason}") from exc

    if isinstance(classified, exceptions.BusyLoadingError):
        raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc

    if isinstance(classified, exceptions.ConnectionError):
        configuration_reason = _redis_connection_configuration_reason(classified)
        if configuration_reason is not None:
            raise RateLimitBackendConfigurationError(f"{prefix} {configuration_reason}") from exc
        raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc

    if isinstance(classified, exceptions.TimeoutError):
        raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc

    if isinstance(classified, exceptions.NoScriptError):
        raise RateLimitBackendUnavailableError(f"{prefix} Redis script unavailable.") from exc

    if isinstance(classified, (exceptions.DataError, exceptions.ClusterCrossSlotError)):
        raise RateLimitBackendConfigurationError(
            f"{prefix} Redis configuration or command error."
        ) from exc

    if (
        type(classified) is exceptions.RedisError
        and len(classified.args) == 1
        and isinstance(classified.args[0], str)
        and classified.args[0].startswith(_REDIS_INVALID_SSL_REQS_PREFIX)
    ):
        raise RateLimitBackendConfigurationError(
            f"{prefix} Redis TLS configuration is invalid."
        ) from exc

    if isinstance(
        classified,
        (
            exceptions.ReadOnlyError,
            exceptions.ClusterError,
            exceptions.TryAgainError,
            exceptions.OutOfMemoryError,
            exceptions.AskError,
        ),
    ):
        raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc

    if isinstance(classified, exceptions.ResponseError):
        message = str(classified).removeprefix("ERR ")
        code = message.partition(" ")[0]
        if code in _REDIS_UNAVAILABLE_REPLY_CODES:
            raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc
        is_lua_error = (
            message.startswith(_REDIS_LUA_ERROR_PREFIXES)
            or _REDIS_LUA_ERROR_LOCATION.search(message) is not None
        )
        embedded_codes: set[str] = set()
        if is_lua_error:
            embedded_codes.update(
                match.group(1) for match in _REDIS_EMBEDDED_DASH_CODE_RE.finditer(message)
            )
            embedded_codes.update(
                match.group(1) for match in _REDIS_SCRIPT_LOCATION_CODE_RE.finditer(message)
            )
        if embedded_codes & _REDIS_UNAVAILABLE_REPLY_CODES:
            raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc
        if (
            code in _REDIS_CONFIGURATION_REPLY_CODES
            or embedded_codes & _REDIS_CONFIGURATION_REPLY_CODES
            or is_lua_error
            or message.startswith(_REDIS_COMMAND_ERROR_PREFIXES)
        ):
            reason = (
                "Redis permission denied."
                if code == "NOPERM" or "NOPERM" in embedded_codes
                else "Redis configuration or command error."
            )
            raise RateLimitBackendConfigurationError(f"{prefix} {reason}") from exc

    raise RateLimitBackendUnavailableError(f"{prefix} Redis backend unavailable.") from exc


def load_lua_script(script_name: str) -> str:
    """Load a Lua script from the lua directory.

    Args:
        script_name: Name of the Lua script (without .lua extension).

    Returns:
        The contents of the Lua script as a string.
    """
    lua_file = importlib.resources.files("rate_limit_patterns.backend.lua").joinpath(
        f"{script_name}.lua"
    )
    return lua_file.read_text()


def iter_missing_scripts(loaded: dict[str, str]) -> Iterator[tuple[str, str]]:
    """Yield (name, content) for Lua scripts not yet present in ``loaded``."""
    for script_name in LUA_SCRIPTS:
        if script_name not in loaded:
            yield script_name, load_lua_script(script_name)


@dataclass(frozen=True, slots=True)
class ScriptCall:
    """A prepared EVALSHA invocation for one rate limit check."""

    keys: list[str]
    args: list[Any]
    multi_key: bool


def build_script_call(
    key: str,
    config: RateLimitConfig,
    now: float | None,
    apply_prefix: Callable[[str], str],
) -> ScriptCall:
    """Build the KEYS/ARGV payload for the algorithm's Lua script.

    Args:
        key: Unprefixed rate limit key.
        config: Rate limit configuration.
        now: Optional Unix timestamp override; None means "use Redis TIME".
        apply_prefix: Backend's key-prefix function.

    Raises:
        RateLimitBackendConfigurationError: For unsupported algorithms.
    """
    current_time = REDIS_TIME_SENTINEL if now is None else now
    if config.algorithm == "token_bucket":
        args: list[Any] = [
            config.burst_size or config.limit,
            config.tokens_per_second,
            current_time,
        ]
        return ScriptCall(keys=[apply_prefix(key)], args=args, multi_key=False)
    if config.algorithm == "sliding_window":
        args = [config.limit, config.period, current_time]
        keys = [apply_prefix(key), apply_prefix(f"{key}:seq")]
        return ScriptCall(keys=keys, args=args, multi_key=True)
    if config.algorithm == "leaky_bucket":
        capacity = config.burst_size or config.limit
        args = [capacity, config.tokens_per_second, current_time]
        return ScriptCall(keys=[apply_prefix(key)], args=args, multi_key=False)
    raise RateLimitBackendConfigurationError(f"Unsupported algorithm: {config.algorithm}")


def parse_script_result(result: list[Any], config: RateLimitConfig) -> RateLimitResult:
    """Parse a Lua script reply [allowed, remaining, retry_after, reset_at, request_count]."""
    allowed = bool(int(result[0]))
    retry_after_raw = int(result[2])
    retry_after: int | None = None
    if not allowed and retry_after_raw != 0:
        retry_after = retry_after_raw
    return RateLimitResult(
        allowed=allowed,
        remaining=int(result[1]),
        limit=config.limit,
        retry_after=retry_after,
        reset_at=float(result[3]),
        request_count=int(result[4]) if len(result) > 4 else 0,
    )


def decode_key_type(key_type_raw: Any) -> str:
    """Normalize a Redis TYPE reply (bytes or str) to a string."""
    if isinstance(key_type_raw, (bytes, bytearray)):
        return key_type_raw.decode("utf-8")
    return str(key_type_raw)


def hash_metrics(full_key: str, state: list[Any]) -> dict[str, Any]:
    """Build the metrics payload for hash-backed state (token/leaky bucket)."""
    metrics: dict[str, Any] = {"key": full_key, "storage_type": "hash"}
    for field, value in zip(HASH_METRIC_FIELDS, state, strict=False):
        metrics[field] = float(value) if value else None
    return metrics


def zset_metrics(full_key: str, count: int, oldest: list[Any]) -> dict[str, Any]:
    """Build the metrics payload for zset-backed state (sliding window)."""
    window_start: float | None = None
    if oldest:
        window_start = float(oldest[0][1]) / 1000
    return {
        "key": full_key,
        "storage_type": "zset",
        "count": count,
        "window_start": window_start,
    }
