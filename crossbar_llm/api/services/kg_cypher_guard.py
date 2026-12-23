"""Static checks that keep caller-supplied Cypher read-only and side-effect free.

This is the first of three layers, not the only one. The query also runs in a
read transaction (Neo4j rejects writes there) with a server-side timeout, and
the deployment should connect as a user with a reader role. The static layer
exists to refuse what those two cannot: procedures with side effects outside
the database (`apoc.load.*` fetches URLs and files, `LOAD CSV` too) and
statements that would leak server internals (`SHOW USERS`, `dbms.*`).

Literals and comments are blanked out before matching, and back-quoted names
are read as plain names, so `WHERE n.name = 'CREATE'` or a property called
`` `set` `` is not refused, while `` `apoc`.`load`.`json` `` still is.
"""
from __future__ import annotations

import re

MAX_QUERY_CHARS = 20_000

# Read-only procedures that are useful for lookups. Compared case-insensitively.
ALLOWED_PROCEDURES: frozenset[str] = frozenset({
    "db.index.fulltext.querynodes",
    "db.index.fulltext.queryrelationships",
    "db.index.vector.querynodes",
    "db.labels",
    "db.relationshiptypes",
    "db.propertykeys",
})

_FORBIDDEN_CLAUSES = (
    "CREATE", "MERGE", "DELETE", "DETACH", "SET", "REMOVE", "DROP", "FOREACH",
    "LOAD", "GRANT", "DENY", "REVOKE", "ALTER", "RENAME", "TERMINATE", "SHOW",
    "USE",
)
# Not preceded by a letter, `_`, `.` or `$`: `n.set`, `$drop` and `toSet` are
# names, not clauses. Digits deliberately do not count, so `1LOAD` is refused:
# a false refusal is safe, a missed keyword is not.
_NOT_AFTER_NAME = r"(?<![A-Za-z_.$])"
_FORBIDDEN_CLAUSE_RE = re.compile(
    _NOT_AFTER_NAME + r"(" + "|".join(_FORBIDDEN_CLAUSES) + r")\b", re.IGNORECASE
)
_IN_TRANSACTIONS_RE = re.compile(r"\bIN\s+(\d+\s+)?(CONCURRENT\s+)?TRANSACTIONS\b", re.IGNORECASE)
_FORBIDDEN_NAMESPACE_RE = re.compile(
    r"(?<![A-Za-z_.])(apoc|dbms|gds|genai)\s*\.", re.IGNORECASE
)
_CALL_RE = re.compile(r"(?<![A-Za-z_.])CALL\s+(?!\{|\()([A-Za-z_][\w]*(?:\s*\.\s*[A-Za-z_][\w]*)*)", re.IGNORECASE)

# One alternation so whichever starts first wins: a `//` inside a string is
# part of the string, and a quote inside a comment is part of the comment.
_MASK_RE = re.compile(
    r"""
      (?P<comment>//[^\n]*|/\*.*?\*/)
    | (?P<string>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")
    | `(?P<name>(?:[^`]|``)*)`
    """,
    re.VERBOSE | re.DOTALL,
)


class UnsafeCypherError(ValueError):
    """The query is not allowed through the programmatic API."""


def _blank(match: re.Match[str]) -> str:
    return " " * len(match.group(0))


def _fenced(text: str, width: int) -> str:
    """`text` padded with spaces to `width`, with a space on each side.

    Neo4j's lexer ends a quoted name at its closing back-quote, so
    `` `x`LOAD `` is a name followed by LOAD. Whatever replaces the quoted
    name must therefore never fuse with the next token.
    """
    return (" " + text + " ").ljust(width)


def _mask(query: str) -> str:
    """Blank out comments and string literals; turn quoted names into `_`s.

    Offsets are kept. A quoted name becomes an identifier of the same length,
    so `` n.`set` `` is a property access, not a SET clause.
    """
    def replace(match: re.Match[str]) -> str:
        if match.group("name") is not None:
            return _fenced("_" * (len(match.group(0)) - 2), len(match.group(0)))
        return _blank(match)

    return _MASK_RE.sub(replace, query)


def _unquote_names(query: str) -> str:
    """Blank comments and strings but unwrap quoted names.

    Used to check procedure and namespace names: `` `apoc`.`load`.`json` `` is
    the same procedure as `apoc.load.json`, so it must be read as one.
    """
    def replace(match: re.Match[str]) -> str:
        if match.group("name") is not None:
            return " " + match.group("name").replace("``", "`") + " "
        return _blank(match)

    return _MASK_RE.sub(replace, query)


def ensure_read_only(query: str) -> str:
    """Return the query, stripped of a trailing `;`, or raise UnsafeCypherError."""
    stripped = query.strip()
    if not stripped:
        raise UnsafeCypherError("The query is empty.")
    if len(stripped) > MAX_QUERY_CHARS:
        raise UnsafeCypherError(f"The query is longer than {MAX_QUERY_CHARS} characters.")

    masked = _mask(stripped).rstrip()
    if masked.endswith(";"):
        masked = masked[:-1]
        stripped = stripped[: len(masked)].rstrip()
    if ";" in masked:
        raise UnsafeCypherError("Only one statement per request is allowed.")
    if "'" in masked or '"' in masked or "`" in masked or "/*" in masked:
        raise UnsafeCypherError("The query has an unterminated string, name or comment.")

    if match := _FORBIDDEN_CLAUSE_RE.search(masked):
        raise UnsafeCypherError(
            f"'{match.group(1).upper()}' is not allowed: the API is read-only. "
            "If it is a name, not a clause, quote it with back-quotes."
        )
    if _IN_TRANSACTIONS_RE.search(masked):
        raise UnsafeCypherError("'IN TRANSACTIONS' is not allowed: the API is read-only.")
    names = _unquote_names(stripped)
    if match := _FORBIDDEN_NAMESPACE_RE.search(names):
        raise UnsafeCypherError(f"'{match.group(1)}.*' procedures and functions are not allowed.")
    for match in _CALL_RE.finditer(names):
        name = re.sub(r"\s+", "", match.group(1)).lower()
        if name not in ALLOWED_PROCEDURES:
            raise UnsafeCypherError(
                f"Procedure '{name}' is not allowed. Allowed: "
                + ", ".join(sorted(ALLOWED_PROCEDURES))
                + "."
            )
    return stripped
