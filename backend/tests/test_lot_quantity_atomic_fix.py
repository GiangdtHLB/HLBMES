"""Audit code review 2026-12 (lỗi #1 - "ultrareview" CEO đọc được): with_for_update() KHÔNG có
tác dụng thật trên dialect SQL Server của SQLAlchemy (MSSQLCompiler.for_update_clause() luôn trả
chuỗi rỗng — xác nhận độc lập bằng cách compile câu lệnh dưới mssql.dialect() so với
sqlite.dialect()/postgresql.dialect()) — pattern cũ
`SELECT...with_for_update() -> lot.quantity = lot.quantity ± x` trên MaterialLot.quantity (cấp
liệu/tiêu thụ mẻ, hoàn NVL, xuất/hoàn/sửa/xóa nhập kho...) không hề khóa dòng trên production
(SQL Server), nên 2 giao dịch gần như đồng thời trên CÙNG 1 lô có thể cùng đọc quantity cũ rồi
cùng ghi đè -> mất 1 lần cộng/trừ (kịch bản thật: "hai người cấp cùng lúc 30kg cho mẻ A và 30kg
cho mẻ B, lô hiện 70kg dù đã xuất 60kg").

Fix (yêu cầu người dùng: "sửa đi chọn cách 2"): thay bằng 1 UPDATE nguyên tử ngay trên CSDL
(`warehouse._adjust_lot_quantity_atomic` — SET quantity = ROUND(quantity + :delta, 4) WHERE
lot_id = :id AND quantity + :delta >= -epsilon, kiểm rowcount) — tuần tự hoá đúng ở cấp DB bất kể
dialect/driver có hỗ trợ lock dòng thật hay không, vì UPDATE luôn giữ lock dòng tới khi transaction
commit/rollback trên mọi RDBMS chính (SQL Server/Postgres/SQLite), không phụ thuộc with_for_update().

File này test trực tiếp hàm service (KHÔNG qua HTTP/TestClient) vì chỉ cần kiểm đúng hành vi ở
tầng DB/transaction, không cần dựng cả app."""

import os
import tempfile
import threading
import time

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest

from app.common import new_id, utcnow
from app.database import SessionLocal, init_db
from app.errors import DomainError
from app.models.master import Material
from app.models.materials import MaterialLot
from app.services import warehouse as warehouse_svc

init_db()


def _make_lot(quantity: float) -> str:
    db = SessionLocal()
    try:
        mat = Material(material_id=new_id(), code=f"ATOMIC-MAT-{new_id()[:8]}", name="Vật tư test", uom="kg")
        db.add(mat)
        db.flush()
        lot = MaterialLot(lot_id=new_id(), lot_code=f"ATOMIC-LOT-{new_id()[:8]}", lot_year=utcnow().year,
                          material_id=mat.material_id, quantity=quantity, uom="kg", created_at=utcnow())
        db.add(lot)
        db.commit()
        return lot.lot_id
    finally:
        db.close()


def _get_quantity(lot_id: str) -> float:
    db = SessionLocal()
    try:
        return db.get(MaterialLot, lot_id).quantity
    finally:
        db.close()


def test_atomic_adjust_decrements_and_increments_correctly():
    lot_id = _make_lot(100.0)
    db = SessionLocal()
    try:
        lot = warehouse_svc._adjust_lot_quantity_atomic(db, lot_id, -30.0)
        assert lot.quantity == pytest.approx(70.0)
        lot = warehouse_svc._adjust_lot_quantity_atomic(db, lot_id, 5.5)
        assert lot.quantity == pytest.approx(75.5)
        db.commit()
    finally:
        db.close()
    assert _get_quantity(lot_id) == pytest.approx(75.5)


def test_atomic_adjust_raises_instead_of_going_negative():
    lot_id = _make_lot(10.0)
    db = SessionLocal()
    try:
        with pytest.raises(DomainError):
            warehouse_svc._adjust_lot_quantity_atomic(db, lot_id, -10.5)
        db.rollback()
    finally:
        db.close()
    # Tồn không bị động tới (rowcount=0 -> không ghi gì) dù giá trị âm-nhẹ đã được chặn.
    assert _get_quantity(lot_id) == pytest.approx(10.0)


def test_concurrent_decrements_do_not_lose_an_update():
    """Mô phỏng ĐÚNG kịch bản báo cáo: 2 giao dịch gần như đồng thời cùng trừ 1 lô. Giao dịch A
    mở transaction, chạy UPDATE (giữ lock ghi SQLite) nhưng CHƯA commit; giao dịch B cố chạy
    UPDATE trên CÙNG lô ngay khi A còn đang giữ lock -> B phải CHỜ (không đọc được giá trị cũ
    rồi ghi đè) tới khi A commit, sau đó B tính lại trên giá trị MỚI. Với pattern cũ (with_for_
    update() no-op trên MSSQL), B sẽ đọc được quantity cũ ngay cả khi A chưa commit -> mất 1 lần
    trừ. Test này xác nhận tổng 2 lần trừ KHÔNG bị mất, bất kể thứ tự A/B hoàn tất."""
    lot_id = _make_lot(100.0)
    a_locked = threading.Event()
    errors = []

    def worker_a():
        db = SessionLocal()
        try:
            warehouse_svc._adjust_lot_quantity_atomic(db, lot_id, -30.0)
            a_locked.set()
            time.sleep(0.5)  # giữ transaction (và lock ghi) mở đủ lâu để B kịp cố ghi đè
            db.commit()
        except Exception as e:  # pragma: no cover - chỉ để lộ lỗi rõ ràng trong assert bên dưới
            errors.append(("a", e))
            db.rollback()
        finally:
            db.close()

    def worker_b():
        assert a_locked.wait(timeout=5), "A không kịp chạy UPDATE trong 5s"
        db = SessionLocal()
        try:
            warehouse_svc._adjust_lot_quantity_atomic(db, lot_id, -30.0)
            db.commit()
        except Exception as e:  # pragma: no cover
            errors.append(("b", e))
            db.rollback()
        finally:
            db.close()

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start()
    tb.start()
    ta.join(timeout=10)
    tb.join(timeout=10)

    assert not errors, errors
    assert _get_quantity(lot_id) == pytest.approx(40.0), (
        "Mất cập nhật: 2 lần trừ 30 từ 100 phải còn lại 40, không phải 70 (chỉ tính 1 lần)")
