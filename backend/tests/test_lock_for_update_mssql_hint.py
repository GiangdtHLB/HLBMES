"""common.py::lock_for_update — verify tại tầng COMPILE SQL (không cần kết nối CSDL thật) rằng
helper mới thực sự thêm được khoá hàng cho SQL Server, trong khi with_for_update() một mình thì
không. Đây là bằng chứng trực tiếp, xác định (không phụ thuộc môi trường có cài SQL Server/Docker
hay không) cho nguyên nhân gốc gây sự cố production 2026-12-12 (duyệt nhập kho TP chạy trùng,
sinh pallet "ma") — xem docstring common.py::lock_for_update và
services/batch_pipeline.py::release_pack_lot_allocation.

Chạy độc lập, không cần CSDL/app khởi động — chỉ compile statement, không execute."""

import os
import tempfile

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"

from sqlalchemy import select
from sqlalchemy.dialects import mssql, postgresql, sqlite

from app.common import lock_for_update
from app.models.master import Material


def _compiled(stmt, dialect):
    return str(stmt.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


def test_plain_with_for_update_alone_has_no_row_lock_hint_on_mssql():
    """Tái hiện đúng lỗi gốc: with_for_update() MỘT MÌNH (cách release_pack_lot_allocation dùng
    TRƯỚC khi sửa) biên dịch ra SELECT hoàn toàn bình thường trên dialect mssql — KHÔNG có
    UPDLOCK/ROWLOCK/bất kỳ khoá hàng nào, dù code tưởng là đã khoá."""
    stmt = select(Material).where(Material.code == "X").with_for_update()
    sql = _compiled(stmt, mssql.dialect())
    assert "UPDLOCK" not in sql.upper()
    assert "ROWLOCK" not in sql.upper()
    assert "WITH (" not in sql.upper()


def test_lock_for_update_adds_updlock_rowlock_hint_on_mssql():
    """Bản vá: lock_for_update() phải biên dịch ra đúng table hint WITH (UPDLOCK, ROWLOCK) khi
    dialect là mssql — đây là khoá hàng THẬT, khác hẳn with_for_update() một mình ở test trên."""
    stmt = lock_for_update(select(Material).where(Material.code == "X"), Material)
    sql = _compiled(stmt, mssql.dialect())
    assert "UPDLOCK" in sql.upper()
    assert "ROWLOCK" in sql.upper()


def test_lock_for_update_hint_does_not_leak_into_other_dialects():
    """Hint "mssql" trong with_hint(..., dialect_name="mssql") CHỈ được áp dụng khi compile cho
    đúng dialect đó — compile cho postgresql/sqlite không được lẫn chuỗi "UPDLOCK"/"ROWLOCK"
    vào, tránh lỗi cú pháp trên 2 dialect kia."""
    stmt = lock_for_update(select(Material).where(Material.code == "X"), Material)
    pg_sql = _compiled(stmt, postgresql.dialect())
    sqlite_sql = _compiled(stmt, sqlite.dialect())
    assert "UPDLOCK" not in pg_sql.upper() and "ROWLOCK" not in pg_sql.upper()
    assert "UPDLOCK" not in sqlite_sql.upper() and "ROWLOCK" not in sqlite_sql.upper()
    # postgresql vẫn phải có FOR UPDATE thật (with_for_update() tự nhiên hỗ trợ dialect này).
    assert "FOR UPDATE" in pg_sql.upper()
