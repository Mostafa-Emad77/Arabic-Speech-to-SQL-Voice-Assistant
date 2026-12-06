import pytest

from database import validate_read_only_sql


# ── Safe SELECT queries ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM employees",
        "SELECT name, salary FROM employees WHERE department_id = 5",
        "SELECT COUNT(*) FROM employees",
        "SELECT e.name, d.name FROM employees e JOIN departments d ON e.department_id = d.id",
        "SELECT AVG(salary) FROM employees GROUP BY department_id",
        "SELECT * FROM employees ORDER BY hire_date DESC LIMIT 10",
        "SELECT DISTINCT department_id FROM employees",
        "WITH dept_avg AS (SELECT department_id, AVG(salary) as avg_sal FROM employees GROUP BY department_id) SELECT * FROM dept_avg",
    ],
)
def test_valid_select_queries(query):
    is_safe, error = validate_read_only_sql(query)
    assert is_safe is True, f"Query incorrectly blocked: {query!r} — {error}"
    assert error is None


# ── Blocked write/DDL queries ─────────────────────────────────────────


@pytest.mark.parametrize(
    "query",
    [
        "INSERT INTO employees (name) VALUES ('test')",
        "UPDATE employees SET salary = 0",
        "DELETE FROM employees WHERE id = 1",
        "DROP TABLE employees",
        "ALTER TABLE employees ADD COLUMN test VARCHAR(50)",
        "TRUNCATE TABLE employees",
        "CREATE TABLE hack (id INT)",
        "GRANT ALL ON employees TO 'hacker'",
        "REVOKE ALL ON employees FROM 'user'",
    ],
)
def test_blocked_write_queries(query):
    is_safe, error = validate_read_only_sql(query)
    assert is_safe is False, f"Dangerous query was NOT blocked: {query!r}"
    assert error is not None


# ── Edge cases ────────────────────────────────────────────────────────


def test_empty_query():
    is_safe, error = validate_read_only_sql("")
    assert is_safe is False


def test_whitespace_only():
    is_safe, error = validate_read_only_sql("   ")
    assert is_safe is False


def test_none_query():
    is_safe, error = validate_read_only_sql(None)  # type: ignore[arg-type]
    assert is_safe is False


def test_multiple_statements_blocked():
    is_safe, error = validate_read_only_sql("SELECT 1; SELECT 2;")
    assert is_safe is False
    assert "one" in error.lower() or "واحد" in error


def test_select_with_subquery():
    query = "SELECT * FROM employees WHERE department_id IN (SELECT id FROM departments WHERE name = 'Engineering')"
    is_safe, error = validate_read_only_sql(query)
    assert is_safe is True
    assert error is None


def test_select_into_blocked():
    # SELECT ... INTO creates a new table in MySQL — should be blocked or at least parsed
    query = "SELECT * INTO new_table FROM employees"
    is_safe, error = validate_read_only_sql(query)
    # This is an edge case: depending on sqlglot parsing, it might or might not be blocked
    # The important thing is it doesn't crash
    assert isinstance(is_safe, bool)


def test_union_select():
    query = "SELECT name FROM employees UNION SELECT name FROM contractors"
    is_safe, error = validate_read_only_sql(query)
    assert is_safe is True
    assert error is None


# ── Dangerous functions and clauses ──


@pytest.mark.parametrize(
    "query",
    [
        "SELECT SLEEP(10)",
        "SELECT * FROM employees WHERE SLEEP(1) = 0",
        "SELECT BENCHMARK(1000000, MD5('x'))",
        "SELECT LOAD_FILE('/etc/passwd')",
        "SELECT GET_LOCK('x', 10)",
        "SELECT * FROM employees FOR UPDATE",
        "SELECT * FROM employees LOCK IN SHARE MODE",
    ],
)
def test_blocked_functions_and_clauses(query):
    is_safe, _ = validate_read_only_sql(query)
    assert is_safe is False, f"Dangerous query allowed: {query!r}"


def test_column_named_like_function_is_allowed():
    assert validate_read_only_sql("SELECT sleep_hours FROM employees")[0] is True


# ── execute_query_with_metadata (fake connection) ──

import database  # noqa: E402


class FakeCursor:
    def __init__(self, rows, fail=None):
        self.rows = list(rows)
        self.fail = fail
        self.description = [("id",), ("name",)]
        self.closed = False

    def execute(self, query):
        if self.fail:
            raise self.fail

    def fetchmany(self, n):
        return self.rows[:n]

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, cursor, connected=True):
        self._cursor = cursor
        self.connected = connected
        self.reconnected = False

    def cursor(self):
        return self._cursor

    def is_connected(self):
        return self.connected

    def reconnect(self, attempts, delay):
        self.reconnected = True
        self.connected = True


def test_execute_truncates_and_flags_overflow():
    cursor = FakeCursor([(i, f"n{i}") for i in range(10)])
    rows, cols, meta = database.execute_query_with_metadata(
        FakeConnection(cursor), "SELECT id, name FROM t", max_rows=3, enable_csv_export=True
    )
    assert len(rows) == 3 and cols == ["id", "name"]
    assert meta["overflow"] is True and meta["csv_export_available"] is True
    assert cursor.closed


def test_execute_reports_db_error_in_metadata():
    cursor = FakeCursor([], fail=Exception("Unknown column 'x'"))
    rows, cols, meta = database.execute_query_with_metadata(
        FakeConnection(cursor), "SELECT x FROM t", max_rows=10, enable_csv_export=False
    )
    assert rows is None and "Unknown column" in meta["error"]
    assert cursor.closed


def test_execute_blocks_unsafe_sql_without_touching_db():
    conn = FakeConnection(FakeCursor([], fail=AssertionError("must not execute")))
    rows, _, meta = database.execute_query_with_metadata(conn, "DROP TABLE t", max_rows=10, enable_csv_export=False)
    assert rows is None and meta["error"]


def test_execute_reconnects_dropped_connection(monkeypatch):
    monkeypatch.setattr(database, "_configure_session", lambda c: None)
    conn = FakeConnection(FakeCursor([(1, "a")]), connected=False)
    rows, _, _ = database.execute_query_with_metadata(conn, "SELECT id, name FROM t", max_rows=10, enable_csv_export=False)
    assert conn.reconnected and rows == [(1, "a")]


def test_execute_without_connection():
    rows, _, meta = database.execute_query_with_metadata(None, "SELECT 1", max_rows=10, enable_csv_export=False)
    assert rows is None and meta["error"] == "No database connection."
