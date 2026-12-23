"""Self-service API keys for the knowledge-graph API, kept in SQLite.

Anyone can get a key from the website by giving a name, an e-mail address and
what they will use it for. Nothing is verified: the details are there so the
operators know who is using the API and can reach them, and the limits on
issuing (per IP per day, per e-mail) keep one person from minting many keys.

Only a SHA-256 digest of each secret is stored. The secret itself is shown to
the requester once and cannot be recovered; a lost key is replaced, not reset.
Keys issued here get the `self_service` tier, with lower limits than the
operator keys in `KG_API_KEYS`.

SQLite is enough for this: one row per key, a lookup per request on an
indexed column, and writes only when a key is issued or revoked. A fresh
connection per call keeps it safe to use from FastAPI's thread pool.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

KEY_PREFIX = "cbk"
SELF_SERVICE_TIER = "self_service"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    key_id      TEXT PRIMARY KEY,
    digest      BLOB NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    email       TEXT NOT NULL,
    purpose     TEXT NOT NULL,
    ip_hash     TEXT,
    created_at  TEXT NOT NULL,
    revoked_at  TEXT
);
CREATE INDEX IF NOT EXISTS api_keys_email ON api_keys (email);
CREATE INDEX IF NOT EXISTS api_keys_ip_created ON api_keys (ip_hash, created_at);
"""


def digest_secret(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _now() -> datetime:
    return datetime.now(tz=UTC)


@dataclass(frozen=True)
class IssuedKey:
    """A newly issued key. `api_key` is the only copy of the secret."""

    key_id: str
    api_key: str
    created_at: datetime


@dataclass(frozen=True)
class StoredKey:
    key_id: str
    name: str
    email: str
    purpose: str
    created_at: datetime
    revoked_at: datetime | None

    @property
    def active(self) -> bool:
        return self.revoked_at is None


class ApiKeyStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            with db:  # commits, or rolls back on error
                yield db
        finally:
            db.close()

    def issue(self, *, name: str, email: str, purpose: str, ip_hash: str | None) -> IssuedKey:
        key_id = secrets.token_hex(6)
        api_key = f"{KEY_PREFIX}_{key_id}_{secrets.token_urlsafe(32)}"
        created_at = _now()
        with self._connect() as db:
            db.execute(
                "INSERT INTO api_keys (key_id, digest, name, email, purpose, ip_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key_id, digest_secret(api_key), name, email.lower(), purpose, ip_hash,
                 created_at.isoformat()),
            )
        return IssuedKey(key_id=key_id, api_key=api_key, created_at=created_at)

    def find_active(self, digest: bytes) -> str | None:
        """The key id for this digest, if the key exists and is not revoked."""
        with self._connect() as db:
            row = db.execute(
                "SELECT key_id FROM api_keys WHERE digest = ? AND revoked_at IS NULL", (digest,)
            ).fetchone()
        return row[0] if row else None

    def active_count_for_email(self, email: str) -> int:
        with self._connect() as db:
            (count,) = db.execute(
                "SELECT count(*) FROM api_keys WHERE email = ? AND revoked_at IS NULL",
                (email.lower(),),
            ).fetchone()
        return int(count)

    def issued_since(self, ip_hash: str, window: timedelta) -> int:
        """Keys issued to this (hashed) IP within `window`, revoked ones included."""
        with self._connect() as db:
            (count,) = db.execute(
                "SELECT count(*) FROM api_keys WHERE ip_hash = ? AND created_at >= ?",
                (ip_hash, (_now() - window).isoformat()),
            ).fetchone()
        return int(count)

    def revoke(self, key_id: str) -> bool:
        """Revoke a key; False if there is no such active key."""
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE key_id = ? AND revoked_at IS NULL",
                (_now().isoformat(), key_id),
            )
        return cursor.rowcount == 1

    def list_keys(self, *, include_revoked: bool = False) -> list[StoredKey]:
        query = "SELECT key_id, name, email, purpose, created_at, revoked_at FROM api_keys"
        if not include_revoked:
            query += " WHERE revoked_at IS NULL"
        with self._connect() as db:
            rows = db.execute(query + " ORDER BY created_at").fetchall()
        return [
            StoredKey(
                key_id=key_id,
                name=name,
                email=email,
                purpose=purpose,
                created_at=datetime.fromisoformat(created_at),
                revoked_at=datetime.fromisoformat(revoked_at) if revoked_at else None,
            )
            for key_id, name, email, purpose, created_at, revoked_at in rows
        ]
