import logging
import os
import re
import threading
from typing import Any

import mysql.connector
from sqlglot import exp, parse
from sqlglot.errors import ParseError

from security import load_security_config

logger = logging.getLogger(__name__)
SECURITY_CONFIG = load_security_config()

# mysql-connector connections are not thread-safe and FastAPI runs sync endpoints in a
# thread pool, so every use of the shared query connection goes through this lock.
db_lock = threading.RLock()

_SAMPLE_ROWS = 3
_SAMPLE_VALUE_MAX_CHARS = 40
_MAX_DISTINCT_VALUES = 12


def _max_execution_ms() -> int:
    try:
        return max(1000, int(os.getenv("SQL_MAX_EXECUTION_MS", "15000")))
    except ValueError:
        return 15000


def _configure_session(connection: Any) -> None:
    """Per-session settings; must be re-applied after every reconnect."""
    cursor = connection.cursor()
    try:
        # Abort runaway SELECTs server-side (milliseconds, MySQL 5.7.8+)
        cursor.execute(f"SET SESSION MAX_EXECUTION_TIME = {_max_execution_ms()}")
    except Exception as e:
        logger.warning("Could not set MAX_EXECUTION_TIME: %s", e)
    finally:
        cursor.close()


def open_connection(database: str | None, readonly: bool = True) -> Any:
    """Open a MySQL connection configured for this app.

    readonly=True uses DB_READONLY_USER/DB_READONLY_PASSWORD when set (a user with only
    SELECT privileges), so generated SQL cannot write even if validation misses something.
    Falls back to DB_USER/DB_PASSWORD.
    """
    user = os.getenv("DB_USER", "root")
    password = os.getenv("DB_PASSWORD", "")
    if readonly and os.getenv("DB_READONLY_USER"):
        user = os.getenv("DB_READONLY_USER", "")
        password = os.getenv("DB_READONLY_PASSWORD", "")

    connection = mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        # Without autocommit the first SELECT opens a REPEATABLE READ transaction that
        # never ends, so the app would keep seeing a stale snapshot of the data.
        autocommit=True,
        # Silently discard rows we didn't fetch (we fetch at most max_rows + 1);
        # otherwise closing the cursor raises "Unread result found".
        consume_results=True,
        connection_timeout=10,
    )
    _configure_session(connection)
    return connection


def connect_to_db(database: str | None = None) -> Any | None:
    try:
        connection = open_connection(database or os.getenv("DB_NAME"), readonly=True)
        logger.info("Connected to MySQL database")
        return connection
    except Exception as e:
        logger.error("Error connecting to database: %s", e)
        return None


def ensure_connected(connection: Any) -> None:
    """Reconnect a dropped connection (server restart, wait_timeout) and restore session settings."""
    if connection.is_connected():
        return
    logger.warning("MySQL connection lost; reconnecting...")
    connection.reconnect(attempts=3, delay=1)
    _configure_session(connection)


def _foreign_keys(cursor: Any) -> dict[tuple[str, str], tuple[str, str]]:
    cursor.execute(
        "SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
        "FROM information_schema.KEY_COLUMN_USAGE "
        "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL"
    )
    return {(t, c): (rt, rc) for t, c, rt, rc in cursor.fetchall()}


def _format_sample(value: Any) -> str:
    if value is None:
        return "NULL"
    text = str(value).replace("\n", " ")
    if len(text) > _SAMPLE_VALUE_MAX_CHARS:
        text = text[:_SAMPLE_VALUE_MAX_CHARS] + "…"
    return text


def get_db_schema(connection: Any) -> str:
    """Describe tables as CREATE TABLE statements, with foreign keys and a few sample rows.

    Sample rows show the LLM what columns actually contain (e.g. that a column holds
    names rather than IDs), which noticeably improves join and filter choices.
    """
    try:
        with db_lock:
            ensure_connected(connection)
            cursor = connection.cursor()
            cursor.execute("SHOW TABLES")
            tables = [row[0] for row in cursor.fetchall()]
            try:
                fks = _foreign_keys(cursor)
            except Exception as e:
                logger.warning("Could not read foreign keys: %s", e)
                fks = {}

            schema: list[str] = []
            for table_name in tables:
                safe_name = table_name.replace("`", "``")
                cursor.execute(f"DESCRIBE `{safe_name}`")
                columns = cursor.fetchall()

                lines = []
                for col in columns:
                    col_name, col_type = col[0], col[1]
                    parts = [f"`{col_name}`", str(col_type), "NOT NULL" if col[2] == "NO" else "NULL"]
                    if col[3] == "PRI":
                        parts.append("PRIMARY KEY")
                    ref = fks.get((table_name, col_name))
                    if ref:
                        parts.append(f"REFERENCES `{ref[0]}`(`{ref[1]}`)")
                    lines.append("    " + " ".join(parts))
                table_schema = f"CREATE TABLE `{table_name}` (\n" + ",\n".join(lines) + "\n);"

                cursor.execute(f"SELECT * FROM `{safe_name}` LIMIT {_SAMPLE_ROWS}")
                samples = cursor.fetchall()
                if samples:
                    header = ", ".join(c[0] for c in columns)
                    rows = "\n".join("--   (" + ", ".join(_format_sample(v) for v in r) + ")" for r in samples)
                    table_schema += f"\n-- Sample rows ({header}):\n{rows}"

                # Exact values of short categorical text columns (status, city, ...) so the
                # LLM filters with the real spelling (e.g. 'ملغي', not a guessed 'ملغية').
                for col in columns:
                    if col[3] == "PRI" or not re.match(r"(var)?char|enum", str(col[1]), re.IGNORECASE):
                        continue
                    safe_col = col[0].replace("`", "``")
                    cursor.execute(
                        f"SELECT DISTINCT `{safe_col}` FROM `{safe_name}` "
                        f"WHERE `{safe_col}` IS NOT NULL LIMIT {_MAX_DISTINCT_VALUES + 1}"
                    )
                    values = [r[0] for r in cursor.fetchall()]
                    if 0 < len(values) <= _MAX_DISTINCT_VALUES:
                        listed = ", ".join(f"'{_format_sample(v)}'" for v in values)
                        table_schema += f"\n-- All values of {col[0]}: {listed}"
                schema.append(table_schema)
            cursor.close()

        return "\n\n".join(schema)
    except Exception as e:
        logger.error("Error getting schema: %s", e)
        return example_db_schema


# Functions that can stall the server, read server files or take locks.
_BLOCKED_FUNCTIONS = re.compile(
    r"\b(SLEEP|BENCHMARK|LOAD_FILE|GET_LOCK|RELEASE_LOCK|RELEASE_ALL_LOCKS|IS_FREE_LOCK|"
    r"IS_USED_LOCK|SYS_EXEC|SYS_EVAL)\s*\(",
    re.IGNORECASE,
)
_BLOCKED_CLAUSES = re.compile(r"\bINTO\s+(OUTFILE|DUMPFILE)\b|\bFOR\s+UPDATE\b|\bLOCK\s+IN\s+SHARE\s+MODE\b", re.IGNORECASE)


def validate_read_only_sql(query: str) -> tuple[bool, str | None]:
    if not query or not query.strip():
        return False, "Generated SQL query is empty."

    normalized_query = query.strip()
    try:
        statements = parse(normalized_query, read="mysql")
    except ParseError:
        return False, "Generated SQL query is invalid and could not be parsed safely."

    if len(statements) != 1:
        return False, "Only one SQL statement is allowed."

    statement = statements[0]
    if statement is None:
        return False, "Generated SQL query is invalid."

    has_select = statement.find(exp.Select) is not None
    if not has_select:
        return False, "Only read-only SELECT queries are allowed."

    blocked_keywords = [
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "TRUNCATE",
        "CREATE",
        "REPLACE",
        "GRANT",
        "REVOKE",
        "MERGE",
        "CALL",
        "EXEC",
        "EXECUTE",
    ]
    blocked_pattern = r"\b(" + "|".join(blocked_keywords) + r")\b"
    if re.search(blocked_pattern, normalized_query, re.IGNORECASE):
        return False, "Blocked SQL keyword detected. Only SELECT queries are permitted."

    blocked_nodes = {
        "ALTER",
        "CALL",
        "COMMAND",
        "COMMIT",
        "CREATE",
        "DELETE",
        "DROP",
        "GRANT",
        "INSERT",
        "MERGE",
        "REVOKE",
        "ROLLBACK",
        "TRANSACTION",
        "TRUNCATE",
        "TRUNCATETABLE",
        "UPDATE",
    }
    for node in statement.walk():
        if type(node).__name__.upper() in blocked_nodes:
            return False, "Blocked SQL operation detected. Only SELECT queries are permitted."

    if _BLOCKED_FUNCTIONS.search(normalized_query):
        return False, "Blocked SQL function detected (e.g. SLEEP, BENCHMARK, LOAD_FILE)."
    if _BLOCKED_CLAUSES.search(normalized_query):
        return False, "Blocked SQL clause detected (file output or row locking)."

    return True, None


def execute_query(connection: Any, query: str) -> tuple[list[tuple[Any, ...]] | None, list[str] | None]:
    results, column_names, _ = execute_query_with_metadata(
        connection,
        query,
        max_rows=SECURITY_CONFIG.max_result_rows,
        enable_csv_export=False,
    )
    return results, column_names


def execute_query_with_metadata(
    connection: Any,
    query: str,
    max_rows: int | None,
    enable_csv_export: bool,
    export_row_limit: int | None = None,
) -> tuple[list[tuple[Any, ...]] | None, list[str] | None, dict[str, Any]]:
    metadata: dict[str, Any] = {
        "row_limit": max_rows,
        "returned_rows": 0,
        "overflow": False,
        "csv_export_available": False,
        "export_row_limit": export_row_limit,
        "error": None,
    }

    is_safe, validation_error = validate_read_only_sql(query)
    if not is_safe:
        logger.warning("Blocked unsafe SQL query: %s", query)
        metadata["error"] = validation_error
        return None, None, metadata

    if connection is None:
        metadata["error"] = "No database connection."
        return None, None, metadata

    try:
        with db_lock:
            ensure_connected(connection)
            cursor = connection.cursor()
            try:
                cursor.execute(query)
                if max_rows is None:
                    results = cursor.fetchall()
                    overflow = False
                else:
                    results = cursor.fetchmany(max_rows + 1)
                    overflow = len(results) > max_rows
                    if overflow:
                        logger.warning("Query result exceeded max row limit (%s). Truncating response.", max_rows)
                        results = results[:max_rows]
                column_names = [desc[0] for desc in cursor.description] if cursor.description else []
            finally:
                cursor.close()  # remaining rows are discarded (consume_results=True)

        metadata["returned_rows"] = len(results)
        metadata["overflow"] = overflow
        metadata["csv_export_available"] = bool(enable_csv_export and overflow)

        return results, column_names, metadata
    except Exception as e:
        logger.error("Error executing query: %s", e)
        metadata["error"] = str(e)
        return None, None, metadata


def test_mode_query(query: str) -> tuple[list[tuple[str, int, str]], list[str]]:
    logger.debug("TEST MODE: Would execute query: %s", query)
    return [
        ("Product A", 100, "Electronics"),
        ("Product B", 200, "Home Goods"),
    ], ["product_name", "price", "category"]


example_db_schema = """\
CREATE TABLE `موظفون` (
    `رقم_الموظف` INT NOT NULL PRIMARY KEY,
    `الاسم` VARCHAR(100) NOT NULL,
    `القسم` VARCHAR(50) NULL,
    `الراتب` DECIMAL(10,2) NULL,
    `تاريخ_التعيين` DATE NULL
);

CREATE TABLE `أقسام` (
    `رقم_القسم` INT NOT NULL PRIMARY KEY,
    `اسم_القسم` VARCHAR(100) NOT NULL,
    `المدير` VARCHAR(100) NULL
);"""
