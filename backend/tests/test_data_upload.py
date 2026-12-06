"""Unit tests for CSV/Excel upload parsing (no MySQL)."""

from datetime import datetime

import pytest

import data_upload as du


def _csv(text: str) -> bytes:
    return text.encode("utf-8")


def test_day_first_dates_are_converted():
    df = du._parse_file("موظفين.csv", _csv("الاسم,تاريخ\nأحمد,10/06/2024\nسارة,25/12/2023\n"))
    assert du._infer_mysql_type(df["تاريخ"]) == "DATE"
    rows = du._rows_for_insert(df)
    assert rows[0][1] == datetime(2024, 6, 10)  # 10 June, not 6 October
    assert rows[1][1] == datetime(2023, 12, 25)


def test_iso_datetimes_become_datetime_columns():
    df = du._parse_file("log.csv", _csv("وقت\n2025-01-02 13:45:00\n2025-01-03 08:00:00\n"))
    assert du._infer_mysql_type(df["وقت"]) == "DATETIME"


def test_non_dates_stay_text():
    df = du._parse_file("x.csv", _csv("كسر,رمز\n1/2,A-1\n3/4,B-2\n"))
    assert du._infer_mysql_type(df["كسر"]).startswith("VARCHAR")
    assert du._rows_for_insert(df)[0] == ["1/2", "A-1"]


def test_mixed_column_with_unparseable_value_stays_text():
    df = du._parse_file("x.csv", _csv("تاريخ\n10/06/2024\n99/99/2024\n"))
    assert du._infer_mysql_type(df["تاريخ"]).startswith("VARCHAR")


def test_missing_values_become_none():
    df = du._parse_file("x.csv", _csv("الاسم,الراتب,تاريخ\nعلي,,\nمنى,5000.5,01/01/2025\n"))
    rows = du._rows_for_insert(df)
    assert rows[0] == ["علي", None, None]
    assert rows[1][1] == 5000.5


def test_numpy_scalars_become_python_types():
    df = du._parse_file("x.csv", _csv("عدد\n1\n2\n"))
    value = du._rows_for_insert(df)[0][0]
    assert type(value) is int


def test_column_names_are_sanitized_and_deduplicated():
    df = du._parse_file("x.csv", _csv("اسم العميل,اسم العميل,1st\na,b,c\n"))
    assert list(df.columns) == ["اسم_العميل", "اسم_العميل_2", "t_1st"]


def test_cp1256_encoded_csv():
    df = du._parse_file("x.csv", "المدينة\nالرياض\n".encode("cp1256"))
    assert df.iloc[0, 0] == "الرياض"


def test_unsupported_file_fails_before_any_database_is_created(monkeypatch):
    def must_not_connect(*args, **kwargs):
        raise AssertionError("database touched for an invalid upload")

    monkeypatch.setattr(du, "_get_admin_connection", must_not_connect)
    with pytest.raises(ValueError, match="غير مدعوم"):
        du.create_database_from_files([("ok.csv", _csv("a\n1\n")), ("bad.txt", b"nope")])


def test_failed_load_drops_half_built_database(monkeypatch):
    dropped = []

    class FakeCursor:
        def execute(self, sql):
            pass

        def close(self):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(du, "_get_admin_connection", lambda database=None: FakeConn())
    monkeypatch.setattr(du, "_load_tables", lambda db, parsed: (_ for _ in ()).throw(RuntimeError("insert failed")))
    monkeypatch.setattr(du, "drop_temp_database", lambda name: dropped.append(name))

    with pytest.raises(RuntimeError, match="insert failed"):
        du.create_database_from_files([("ok.csv", _csv("a\n1\n"))])
    assert len(dropped) == 1 and dropped[0].startswith(du.TEMP_DB_PREFIX)


def test_size_limits():
    with pytest.raises(ValueError):
        du.create_database_from_files([("f.csv", b"a\n1\n")] * (du.MAX_FILES + 1))
