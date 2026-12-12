"""database.py::_attach_mssql_timeouts / _configure_mssql_connection — sự cố production
2026-12-06/12: 1 câu lệnh bị khoá (giao dịch release dài giữ khoá hàng/bảng) treo VÔ HẠN vì
trước đây chỉ có timeout ĐĂNG NHẬP, không có timeout CHO TỪNG CÂU LỆNH. Không có SQL Server
thật trong môi trường này nên test ở 2 mức:
1. _configure_mssql_connection() với 1 connection GIẢ (không cần pyodbc/SQL Server thật) —
   chứng minh đúng logic: set dbapi_conn.timeout + chạy SET LOCK_TIMEOUT.
2. _attach_mssql_timeouts() với engine SQLite THẬT — chứng minh no-op đúng cho dialect khác
   mssql (nếu lỡ áp dụng logic trên cho sqlite, mở connection thật sẽ raise AttributeError vì
   sqlite3.Connection không có thuộc tính .timeout gán tự do được — test này sẽ bắt được ngay
   nếu dialect-guard bị gỡ nhầm)."""

import os
import tempfile

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"

from sqlalchemy import create_engine

from app import database


class _FakeCursor:
    def __init__(self, sink):
        self._sink = sink
        self.closed = False

    def execute(self, sql):
        self._sink.append(sql)

    def close(self):
        self.closed = True


class _FakeDbapiConn:
    def __init__(self):
        self.timeout = None
        self.executed = []

    def cursor(self):
        return _FakeCursor(self.executed)


def test_configure_mssql_connection_sets_query_and_lock_timeout():
    conn = _FakeDbapiConn()
    database._configure_mssql_connection(conn)
    assert conn.timeout == database.MSSQL_QUERY_TIMEOUT_S
    assert any(f"SET LOCK_TIMEOUT {database.MSSQL_LOCK_TIMEOUT_MS}" in s for s in conn.executed), conn.executed


def test_configure_mssql_connection_timeouts_are_env_configurable(monkeypatch):
    monkeypatch.setattr(database, "MSSQL_QUERY_TIMEOUT_S", 123)
    monkeypatch.setattr(database, "MSSQL_LOCK_TIMEOUT_MS", 45678)
    conn = _FakeDbapiConn()
    database._configure_mssql_connection(conn)
    assert conn.timeout == 123
    assert any("SET LOCK_TIMEOUT 45678" in s for s in conn.executed)


def test_attach_mssql_timeouts_is_noop_on_real_sqlite_dialect():
    """Dialect thật là "sqlite" -> _attach_mssql_timeouts() không được đăng ký gì cả — mở
    connection + chạy câu lệnh bình thường phải trót lọt, không bị ảnh hưởng."""
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    database._attach_mssql_timeouts(eng)
    from sqlalchemy import text
    with eng.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1
    eng.dispose()


def test_attach_mssql_timeouts_fires_configure_when_dialect_is_mssql(monkeypatch):
    """engine.dialect.name == "mssql" (giả lập, không cần SQL Server thật) -> listener "connect"
    PHẢI được đăng ký và THỰC SỰ CHẠY khi mở connection — chứng minh bằng chính hiệu ứng phụ
    của nó: _configure_mssql_connection() gán dbapi_conn.timeout, mà sqlite3.Connection THẬT
    không cho gán thuộc tính tự do (AttributeError) — nếu test này không raise đúng lỗi đó tức
    listener đã KHÔNG chạy (dialect-guard bị gỡ nhầm hoặc logic sai)."""
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    monkeypatch.setattr(eng.dialect, "name", "mssql")
    database._attach_mssql_timeouts(eng)
    try:
        with eng.connect():
            pass
        raise AssertionError("Kỳ vọng AttributeError khi listener cố set .timeout trên sqlite3.Connection thật")
    except AttributeError as exc:
        assert "timeout" in str(exc)
    finally:
        eng.dispose()
