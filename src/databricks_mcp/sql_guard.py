"""Read-only SQL guard.

Parses incoming SQL with sqlglot and rejects anything that isn't a pure
read statement. Conservative by design: if we can't prove a statement is
read-only, we refuse it.

Public surface: :func:`assert_readonly`. Raises :class:`ReadOnlyViolation`
on any failure; returns ``None`` on success.

Databricks dialect notes (sqlglot 30.x):
- ``SHOW ...`` and ``EXPLAIN ...`` are not modelled with dedicated AST nodes;
  they fall back to :class:`exp.Command` with ``this='SHOW'`` / ``this='EXPLAIN'``
  and the body kept as a string literal in ``expression``.
- ``DESCRIBE`` parses to :class:`exp.Describe`, ``USE`` to :class:`exp.Use`,
  ``SET`` to :class:`exp.Set`.
"""

from __future__ import annotations

import logging

import sqlglot
from sqlglot import expressions as exp
from sqlglot.errors import ParseError

from .errors import ReadOnlyViolation

# sqlglot logs "Falling back to parsing as a Command" warnings to a logger.
# Silence them — we handle Command nodes deliberately.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

DIALECT = "databricks"

# Root expression types that are intrinsically read-only.
# (SetOperation covers Union/Intersect/Except in sqlglot 30.x.)
_READ_ROOT_TYPES: tuple[type[exp.Expression], ...] = (
    exp.Select,
    exp.SetOperation,
    exp.Describe,
)

# Command "verbs" we accept when sqlglot falls back to a generic Command node.
# Anything not in this set is rejected.
_ALLOWED_COMMAND_VERBS: frozenset[str] = frozenset({"SHOW", "EXPLAIN"})

# Any of these appearing anywhere in the tree is grounds for rejection.
# Catches CTE bodies that wrap writes, set-op branches with writes, etc.
_FORBIDDEN_TYPES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.AlterColumn,
    exp.TruncateTable,
    exp.Use,
    exp.Set,
    exp.SetItem,
    exp.Pragma,
    exp.Copy,
    exp.Grant,
    exp.Revoke,
)


def assert_readonly(sql: str) -> None:
    """Validate that ``sql`` is a single read-only statement.

    Raises :class:`ReadOnlyViolation` with an explanation if not.
    """
    if sql is None or not sql.strip():
        raise ReadOnlyViolation("Empty SQL is not allowed.")

    try:
        parsed = sqlglot.parse(sql, read=DIALECT)
    except ParseError as e:
        raise ReadOnlyViolation(
            f"Could not parse SQL ({e}). Refusing for safety."
        ) from e

    non_empty = [p for p in parsed if p is not None]
    if len(non_empty) == 0:
        raise ReadOnlyViolation("No parseable statement found.")
    if len(non_empty) > 1:
        raise ReadOnlyViolation(
            "Multi-statement bodies are not allowed. Send one statement at a time."
        )

    _check_node(non_empty[0], depth=0)


def _check_node(node: exp.Expression, depth: int) -> None:
    """Validate one (possibly wrapped) statement node."""
    if depth > 4:
        raise ReadOnlyViolation("SQL nests too deeply for the read-only guard to validate.")

    # sqlglot represents EXPLAIN/SHOW as fallback Command nodes in the
    # Databricks dialect. Treat them explicitly.
    if isinstance(node, exp.Command):
        verb = str(node.this or "").upper()
        if verb not in _ALLOWED_COMMAND_VERBS:
            raise ReadOnlyViolation(
                f"Statement '{verb or 'UNKNOWN'}' is not in the read-only allow-list."
            )

        if verb == "EXPLAIN":
            body_sql = _extract_command_body(node)
            if not body_sql.strip():
                raise ReadOnlyViolation("EXPLAIN with no statement is not allowed.")
            try:
                inner_parsed = sqlglot.parse(body_sql, read=DIALECT)
            except ParseError as e:
                raise ReadOnlyViolation(
                    f"Could not parse EXPLAIN body ({e}). Refusing for safety."
                ) from e
            inner_non_empty = [p for p in inner_parsed if p is not None]
            if len(inner_non_empty) != 1:
                raise ReadOnlyViolation("EXPLAIN body must be a single statement.")
            _check_node(inner_non_empty[0], depth + 1)
            return

        # verb == SHOW: nothing to recurse into; SHOW is intrinsically read-only.
        return

    # Root must be one of the allow-listed AST node types.
    if not isinstance(node, _READ_ROOT_TYPES):
        raise ReadOnlyViolation(
            f"Root statement type '{type(node).__name__}' is not allowed. "
            "Only SELECT / WITH / SHOW / DESCRIBE / EXPLAIN / set-ops are permitted."
        )

    # Deep walk: forbid any write/DDL/session-state node anywhere in the tree.
    # This is what catches CTE bodies that smuggle in an INSERT/DELETE/MERGE.
    for sub in node.walk():
        if isinstance(sub, _FORBIDDEN_TYPES):
            raise ReadOnlyViolation(
                f"Forbidden node '{type(sub).__name__}' found inside statement. "
                "Only read operations are allowed."
            )
        # Nested raw Command (e.g. an EXPLAIN inside a CTE) is suspicious enough
        # to refuse rather than try to introspect.
        if isinstance(sub, exp.Command) and sub is not node:
            raise ReadOnlyViolation(
                f"Nested raw statement '{sub.this}' is not allowed."
            )


def _extract_command_body(node: exp.Command) -> str:
    """Return the body text of a Command node (the part after the verb).

    sqlglot stores it as a string Literal in ``args['expression']``; older
    versions sometimes stored a plain str. Handle both.
    """
    raw = node.args.get("expression")
    if raw is None:
        return ""
    if isinstance(raw, exp.Literal):
        return str(raw.this or "")
    if isinstance(raw, exp.Expression):
        return raw.sql(dialect=DIALECT)
    return str(raw)
