"""API keys and rate limits for the programmatic knowledge-graph API.

The browser API identifies visitors by a signed cookie and limits them by IP.
Neither fits other programs (BioAgents, notebooks, MCP clients): they have no
cookie jar worth relying on, and several of them may share one egress IP. They
present a bearer key instead, and limits are counted per key.

REST and MCP share one `ApiAccess`, so a client's budget is the same whichever
transport it uses.

Two kinds of key exist. Operator keys come from `KG_API_KEYS` (partners such as
BioAgents). Self-service keys are issued on the website and kept in
`ApiKeyStore`; they get lower limits and cannot use `ask`, which is billed to
this server.
"""
from __future__ import annotations

import hmac
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from fastapi import Depends, HTTPException, Request, status
from limits import RateLimitItem, parse_many
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter

from crossbar_llm.agent_tools.logging_config import get_logger
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.services.api_key_store import ApiKeyStore, digest_secret

logger = get_logger(__name__)

BEARER_PREFIX = "bearer "
MIN_SECRET_CHARS = 16

Tier = Literal["operator", "self_service"]


@dataclass(frozen=True)
class ApiClient:
    """An authenticated caller. `name` is safe to log; the key never is."""

    name: str
    tier: Tier = "operator"
    key_id: str | None = None  # set for self-service keys


@dataclass(frozen=True)
class TierLimits:
    rate_limit: str
    max_concurrent: int


class AccessDeniedError(Exception):
    """Why a request was refused, with the HTTP status that says so."""

    def __init__(self, status_code: int, detail: str, headers: dict[str, str] | None = None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers or {}


def _digest(secret: str) -> bytes:
    return digest_secret(secret)


def parse_api_keys(raw: str | None) -> dict[bytes, ApiClient]:
    """`name:secret,secret2` -> {sha256(secret): ApiClient(name)}.

    A bare secret gets a stable name derived from its hash, so logs can still
    tell clients apart without ever containing the secret. A bare secret must
    not contain `:` (it would be read as `name:secret`). Errors never echo the
    secret, only the entry's position.
    """
    keys: dict[bytes, ApiClient] = {}
    names: set[str] = set()
    for position, entry in enumerate((raw or "").split(","), start=1):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, secret = entry.partition(":")
        if not sep:
            name, secret = "", entry
        name, secret = name.strip(), secret.strip()
        if len(secret) < MIN_SECRET_CHARS:
            raise ValueError(
                f"KG_API_KEYS entry {position}: the secret must be at least "
                f"{MIN_SECRET_CHARS} characters."
            )
        digest = _digest(secret)
        name = name or f"key-{digest.hex()[:8]}"
        if digest in keys or name in names:
            raise ValueError(
                f"KG_API_KEYS entry {position}: duplicate client name or secret."
            )
        keys[digest] = ApiClient(name=name)
        names.add(name)
    return keys


class ApiAccess:
    """Authenticates bearer keys and enforces per-key rate limits in memory.

    In-memory counters are per process: with N replicas a key effectively gets
    N times the limit. That is acceptable for the single-instance deployment;
    swap `MemoryStorage` for a shared one before scaling out.
    """

    def __init__(
        self,
        keys: dict[bytes, ApiClient],
        *,
        rate_limit: str,
        ask_rate_limit: str,
        max_concurrent: int = 4,
        store: ApiKeyStore | None = None,
        self_service: TierLimits | None = None,
    ):
        self._keys = keys
        self.store = store
        self._max_concurrent: dict[Tier, int] = {
            "operator": max_concurrent,
            "self_service": self_service.max_concurrent if self_service else 1,
        }
        self._in_flight: dict[str, int] = {}
        self._in_flight_lock = threading.Lock()
        self._limiter = MovingWindowRateLimiter(MemoryStorage())
        self._limits: dict[tuple[Tier, str], list[RateLimitItem]] = {
            ("operator", "default"): parse_many(rate_limit),
            ("operator", "ask"): parse_many(ask_rate_limit),
            ("self_service", "default"): parse_many(
                self_service.rate_limit if self_service else "1/minute"
            ),
        }

    @classmethod
    def from_settings(cls, settings: Settings) -> ApiAccess:
        raw = settings.env_settings.kg_api_keys
        self_service = settings.env_settings.kg_api_self_service_enabled
        return cls(
            parse_api_keys(raw.get_secret_value() if raw else None),
            rate_limit=settings.kg_api_rate_limit,
            ask_rate_limit=settings.kg_api_ask_rate_limit,
            max_concurrent=settings.kg_api_max_concurrent_per_key,
            store=ApiKeyStore(settings.kg_api_key_db_file) if self_service else None,
            self_service=TierLimits(
                rate_limit=settings.kg_api_self_service_rate_limit,
                max_concurrent=settings.kg_api_self_service_max_concurrent,
            ),
        )

    @property
    def enabled(self) -> bool:
        return bool(self._keys) or self.store is not None

    def authenticate(self, authorization: str | None) -> ApiClient:
        if not self.enabled:
            raise AccessDeniedError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "The programmatic knowledge-graph API is not enabled on this server.",
            )
        if not authorization or not authorization.lower().startswith(BEARER_PREFIX):
            raise AccessDeniedError(
                status.HTTP_401_UNAUTHORIZED,
                "Missing API key. Send 'Authorization: Bearer <key>'.",
                {"WWW-Authenticate": "Bearer"},
            )
        presented = _digest(authorization[len(BEARER_PREFIX):].strip())
        # Compare against every key, not a dict lookup, so the time taken does
        # not depend on which (if any) key matched.
        match: ApiClient | None = None
        for digest, client in self._keys.items():
            if hmac.compare_digest(digest, presented):
                match = client
        if match is None and self.store is not None:
            # An indexed lookup by digest. Timing reveals nothing usable: the
            # digest of a guessed secret says nothing about any stored one.
            if key_id := self.store.find_active(presented):
                match = ApiClient(name=f"self-{key_id}", tier="self_service", key_id=key_id)
        if match is None:
            raise AccessDeniedError(
                status.HTTP_401_UNAUTHORIZED,
                "Invalid API key.",
                {"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
        return match

    def enforce(self, client: ApiClient, bucket: str = "default") -> None:
        limits = self._limits.get((client.tier, bucket))
        if limits is None:
            raise AccessDeniedError(
                status.HTTP_403_FORBIDDEN,
                f"'{bucket}' is not available with a self-service key.",
            )
        for item in limits:
            if not self._limiter.hit(item, bucket, client.name):
                logger.warning(
                    "KG API rate limit exceeded",
                    event_type="kg_api_rate_limited",
                    component="ApiAccess.enforce",
                    client=client.name,
                    bucket=bucket,
                    limit=str(item),
                )
                raise AccessDeniedError(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"Rate limit exceeded ({item}) for this API key.",
                    {"Retry-After": str(item.get_expiry())},
                )

    def admit(self, authorization: str | None, bucket: str = "default") -> ApiClient:
        client = self.authenticate(authorization)
        self.enforce(client, bucket)
        return client

    def acquire_slot(self, client: ApiClient) -> None:
        """Take one of the client's concurrent-request slots, or refuse with 429.

        The rate limit counts requests; this bounds how many of them may hold a
        worker thread and a Neo4j transaction at the same time.
        """
        with self._in_flight_lock:
            in_flight = self._in_flight.get(client.name, 0)
            limit = self._max_concurrent[client.tier]
            if in_flight >= limit:
                raise AccessDeniedError(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"At most {limit} concurrent requests per API key.",
                    {"Retry-After": "1"},
                )
            self._in_flight[client.name] = in_flight + 1

    def release_slot(self, client: ApiClient) -> None:
        with self._in_flight_lock:
            self._in_flight[client.name] = max(0, self._in_flight.get(client.name, 0) - 1)

    @contextmanager
    def slot(self, client: ApiClient) -> Iterator[None]:
        self.acquire_slot(client)
        try:
            yield
        finally:
            self.release_slot(client)


@lru_cache()
def get_api_access() -> ApiAccess:
    return ApiAccess.from_settings(Settings())


def require_api_client(
    request: Request, access: ApiAccess = Depends(get_api_access)
) -> Iterator[ApiClient]:
    """FastAPI dependency: the authenticated, rate-limited caller, holding a slot."""
    try:
        client = access.admit(request.headers.get("authorization"))
        access.acquire_slot(client)
    except AccessDeniedError as error:
        raise HTTPException(
            status_code=error.status_code, detail=error.detail, headers=error.headers
        ) from None
    try:
        yield client
    finally:
        access.release_slot(client)
