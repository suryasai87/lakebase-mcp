"""SQL statement governance using sqlglot AST parsing.

Replaces regex WRITE_PATTERNS with proper SQL parsing that handles:
- CTEs (WITH ... INSERT INTO)
- Subqueries
- Multi-statement SQL
- Dialect-specific syntax (Postgres)
"""
import re
import logging
from enum import Enum
from typing import Optional
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

logger = logging.getLogger(__name__)


class SQLStatementType(str, Enum):
    """All 17 SQL statement types with governance."""

    SELECT = "select"
    INSERT = "insert"
    UPDATE = "update"
    DELETE = "delete"
    CREATE = "create"
    DROP = "drop"
    ALTER = "alter"
    MERGE = "merge"
    TRUNCATE = "truncate"
    GRANT = "grant"
    REVOKE = "revoke"
    USE = "use"
    SHOW = "show"
    DESCRIBE = "describe"
    EXPLAIN = "explain"
    SET = "set"
    CALL = "call"


# Map sqlglot expression types to our statement types
# Note: sqlglot v28+ uses exp.Alter (not AlterTable), exp.TruncateTable, exp.Grant
_EXPRESSION_MAP: dict[type, SQLStatementType] = {
    exp.Select: SQLStatementType.SELECT,
    exp.Union: SQLStatementType.SELECT,
    exp.Intersect: SQLStatementType.SELECT,
    exp.Except: SQLStatementType.SELECT,
    exp.Insert: SQLStatementType.INSERT,
    exp.Update: SQLStatementType.UPDATE,
    exp.Delete: SQLStatementType.DELETE,
    exp.Create: SQLStatementType.CREATE,
    exp.Drop: SQLStatementType.DROP,
    exp.Alter: SQLStatementType.ALTER,
    exp.AlterColumn: SQLStatementType.ALTER,
    exp.Merge: SQLStatementType.MERGE,
    exp.TruncateTable: SQLStatementType.TRUNCATE,
    exp.Grant: SQLStatementType.GRANT,
}

# Pre-built profiles
PROFILES: dict[str, set[SQLStatementType]] = {
    "read_only": {
        SQLStatementType.SELECT,
        SQLStatementType.SHOW,
        SQLStatementType.DESCRIBE,
        SQLStatementType.EXPLAIN,
    },
    "analyst": {
        SQLStatementType.SELECT,
        SQLStatementType.SHOW,
        SQLStatementType.DESCRIBE,
        SQLStatementType.EXPLAIN,
        SQLStatementType.INSERT,
        SQLStatementType.SET,
    },
    "developer": {
        SQLStatementType.SELECT,
        SQLStatementType.INSERT,
        SQLStatementType.UPDATE,
        SQLStatementType.DELETE,
        SQLStatementType.CREATE,
        SQLStatementType.ALTER,
        SQLStatementType.SHOW,
        SQLStatementType.DESCRIBE,
        SQLStatementType.EXPLAIN,
        SQLStatementType.SET,
        SQLStatementType.CALL,
    },
    "admin": set(SQLStatementType),
}


@dataclass
class SQLCheckResult:
    """Result of checking a SQL statement against the policy."""

    allowed: bool
    statement_type: Optional[SQLStatementType] = None
    error_message: Optional[str] = None
    parsed_types: list[SQLStatementType] = field(default_factory=list)


class SQLGovernor:
    """Parses SQL and enforces statement-type permissions.

    Uses sqlglot with postgres dialect for accurate parsing.
    Falls back to regex for unparseable statements (defense-in-depth).
    """

    def __init__(self, allowed_types: set[SQLStatementType]):
        self._allowed = allowed_types

    @property
    def allowed_types(self) -> set[SQLStatementType]:
        return self._allowed.copy()

    def statements(self, sql: str) -> list[Optional[SQLStatementType]]:
        """Classify each statement in a SQL string, one entry per statement.

        ``None`` marks a statement that could not be classified (transaction
        control such as BEGIN/COMMIT, DO blocks, VACUUM, ...). Use this to
        count statements; ``check()`` denies any SQL containing a ``None``.
        """
        return [top for top, _ in self._analyze(sql)]

    def classify(self, sql: str) -> list[SQLStatementType]:
        """Classify a SQL string into statement types.

        Handles multi-statement SQL (semicolon-separated) and data-modifying
        CTEs (``WITH d AS (DELETE ...) SELECT`` yields SELECT and DELETE).
        Unclassifiable statements are omitted; see ``statements()``.
        Uses postgres dialect for accurate Lakebase parsing.
        """
        return self._flatten(self._analyze(sql))

    @staticmethod
    def _flatten(analysis) -> list[SQLStatementType]:
        types: list[SQLStatementType] = []
        for top, nested in analysis:
            if top:
                types.append(top)
            types.extend(nested)
        return types

    def _analyze(
        self, sql: str
    ) -> list[tuple[Optional[SQLStatementType], list[SQLStatementType]]]:
        """Return (statement type, nested write types) for each statement."""
        try:
            statements = sqlglot.parse(sql, dialect="postgres")
        except sqlglot.errors.ParseError:
            return [(t, []) for t in self._fallback_statements(sql)]

        result = []
        for stmt in statements:
            if stmt is None:
                continue
            stmt_type = self._classify_expression(stmt)
            if not stmt_type:
                # Try regex fallback for this individual statement
                stmt_type = self._regex_fallback(stmt.sql(dialect="postgres"))
            result.append((stmt_type, self._nested_writes(stmt, stmt_type)))
        return result

    def _nested_writes(
        self, node: exp.Expression, top: Optional[SQLStatementType]
    ) -> list[SQLStatementType]:
        """Write operations hidden inside a statement (data-modifying CTEs, SELECT INTO).

        Postgres only allows data-modifying statements in a WITH clause, so only
        the WITH clause is searched (MERGE's own WHEN ... UPDATE/INSERT are not
        separate writes).
        """
        nested: list[SQLStatementType] = []
        with_clause = node.args.get("with_") or node.args.get("with")
        if with_clause is not None:
            for child in with_clause.find_all(exp.Insert, exp.Update, exp.Delete, exp.Merge):
                child_type = _EXPRESSION_MAP[type(child)]
                if child_type != top and child_type not in nested:
                    nested.append(child_type)
        if isinstance(node, exp.Select) and node.args.get("into"):
            nested.append(SQLStatementType.CREATE)
        return nested

    def _fallback_statements(self, sql: str) -> list[Optional[SQLStatementType]]:
        """Regex-classify each statement of SQL that sqlglot cannot parse.

        Splits on semicolon tokens (the tokenizer understands quotes, dollar
        quoting and comments) so a stacked statement after an unparseable one
        is still seen and classified.
        """
        try:
            tokens = sqlglot.tokenize(sql, read="postgres")
        except Exception:
            logger.warning(f"Could not tokenize SQL, will deny: {sql[:100]}")
            return [None]

        types: list[Optional[SQLStatementType]] = []
        start = 0
        for end in [t.start for t in tokens if t.token_type == TokenType.SEMICOLON] + [len(sql)]:
            part = sql[start:end].strip()
            start = end + 1
            if part:
                types.append(self._regex_fallback(part))
        if None in types:
            logger.warning(f"Could not parse SQL, will deny: {sql[:100]}")
        return types

    def check(self, sql: str) -> SQLCheckResult:
        """Check if SQL is allowed by current policy."""
        analysis = self._analyze(sql)
        statements = [top for top, _ in analysis]
        types = self._flatten(analysis)

        if not statements:
            return SQLCheckResult(
                allowed=False,
                error_message="Could not determine SQL statement type.",
            )

        if None in statements:
            return SQLCheckResult(
                allowed=False,
                parsed_types=types,
                error_message=(
                    "Could not determine the type of every statement. Transaction "
                    "control (BEGIN/COMMIT/ROLLBACK), DO blocks and other "
                    "unsupported statements are not allowed."
                ),
            )

        for stmt_type in types:
            if stmt_type not in self._allowed:
                allowed_list = sorted(t.value for t in self._allowed)
                return SQLCheckResult(
                    allowed=False,
                    statement_type=stmt_type,
                    parsed_types=types,
                    error_message=(
                        f"Statement type '{stmt_type.value}' is not allowed. "
                        f"Permitted types: {', '.join(allowed_list)}"
                    ),
                )

        return SQLCheckResult(
            allowed=True,
            statement_type=types[0],
            parsed_types=types,
        )

    def is_write(self, sql: str) -> bool:
        """Check if SQL contains any write operations (for routing decisions)."""
        read_types = {
            SQLStatementType.SELECT,
            SQLStatementType.SHOW,
            SQLStatementType.DESCRIBE,
            SQLStatementType.EXPLAIN,
            SQLStatementType.SET,
        }
        analysis = self._analyze(sql)
        if any(top is None for top, _ in analysis):
            return True  # unknown statements are treated as writes
        return any(t not in read_types for t in self._flatten(analysis))

    def _classify_expression(
        self, node: exp.Expression
    ) -> Optional[SQLStatementType]:
        """Map a sqlglot expression node to a SQLStatementType."""
        for expr_type, stmt_type in _EXPRESSION_MAP.items():
            if isinstance(node, expr_type):
                return stmt_type

        # Handle Command expressions (EXPLAIN, SHOW, REVOKE, CALL, etc.)
        # In sqlglot v28+, EXPLAIN and SHOW are parsed as Command nodes.
        if isinstance(node, exp.Command):
            cmd = node.this.upper() if isinstance(node.this, str) else ""
            cmd_map = {
                "EXPLAIN": SQLStatementType.EXPLAIN,
                "REVOKE": SQLStatementType.REVOKE,
                "SHOW": SQLStatementType.SHOW,
                "SET": SQLStatementType.SET,
                "CALL": SQLStatementType.CALL,
            }
            return cmd_map.get(cmd)

        # SetItem for SET statements
        if isinstance(node, exp.SetItem) or isinstance(node, exp.Set):
            return SQLStatementType.SET

        # Describe
        if isinstance(node, exp.Describe):
            return SQLStatementType.DESCRIBE

        # Use
        if isinstance(node, exp.Use):
            return SQLStatementType.USE

        logger.debug(f"Unrecognized expression type: {type(node).__name__}")
        return None

    def _regex_fallback(self, sql: str) -> Optional[SQLStatementType]:
        """Regex fallback for statements sqlglot cannot parse."""
        stripped = sql.strip().upper()
        patterns = [
            (r"^SELECT\b", SQLStatementType.SELECT),
            (r"^INSERT\b", SQLStatementType.INSERT),
            (r"^UPDATE\b", SQLStatementType.UPDATE),
            (r"^DELETE\b", SQLStatementType.DELETE),
            (r"^CREATE\b", SQLStatementType.CREATE),
            (r"^DROP\b", SQLStatementType.DROP),
            (r"^ALTER\b", SQLStatementType.ALTER),
            (r"^MERGE\b", SQLStatementType.MERGE),
            (r"^TRUNCATE\b", SQLStatementType.TRUNCATE),
            (r"^GRANT\b", SQLStatementType.GRANT),
            (r"^REVOKE\b", SQLStatementType.REVOKE),
            (r"^EXPLAIN\b", SQLStatementType.EXPLAIN),
            (r"^SHOW\b", SQLStatementType.SHOW),
            (r"^DESCRIBE\b", SQLStatementType.DESCRIBE),
            (r"^SET\b", SQLStatementType.SET),
            (r"^CALL\b", SQLStatementType.CALL),
            (r"^USE\b", SQLStatementType.USE),
            # CTE detection
            (r"^WITH\b.*\bSELECT\b", SQLStatementType.SELECT),
            (r"^WITH\b.*\bINSERT\b", SQLStatementType.INSERT),
            (r"^WITH\b.*\bUPDATE\b", SQLStatementType.UPDATE),
            (r"^WITH\b.*\bDELETE\b", SQLStatementType.DELETE),
        ]
        for pattern, stmt_type in patterns:
            if re.match(pattern, stripped, re.DOTALL):
                return stmt_type
        return None
