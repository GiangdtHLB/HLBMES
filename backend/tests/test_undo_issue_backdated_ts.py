"""Audit code review 2026-12 (lỗi #9 - "ultrareview" CEO đọc được): undo_issue() hoàn lại 1 giao
dịch Xuất tự do (có thể đã khai lùi ngày qua issue(issued_at=...)) bằng return_stock() — nhưng
return_stock() trước đây KHÔNG có tham số `ts`, luôn ghi StockMovement("return") với ts=utcnow()
THẬT, bất kể ngày hiệu lực của giao dịch xuất gốc đang được hoàn.

Hệ quả: nếu giao dịch xuất gốc có ts=T1 (khai lùi ngày), sau đó được hoàn tác ở thời điểm T2 (hôm
nay), cặp xuất(T1)/hoàn trả(T2) KHÔNG triệt tiêu nhau khi dựng lại tồn as-of cho bất kỳ mốc nào
nằm GIỮA T1 và T2 — as-of thấy đã bị xuất (T1 đã qua) nhưng CHƯA thấy được hoàn (T2 chưa tới) ->
báo tồn thiếu oan đúng bằng số lượng đã hoàn.

Fix: return_stock() nhận thêm `ts=None` (mặc định utcnow() như cũ, không đổi hành vi 2 lời gọi
khác), undo_issue() truyền lại `ts=mv.ts` (ngày hiệu lực GỐC của giao dịch đang hoàn) — mirror
đúng cách undo_fulfill_line đã làm cho transfer()/_transfer_lot().

File này test trực tiếp hàm service (KHÔNG qua HTTP/TestClient), theo cùng cách tiếp cận với
test_lot_quantity_atomic_fix.py."""

import os
import tempfile
from datetime import timedelta

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest

from app.common import Role, new_id, utcnow
from app.database import SessionLocal, init_db
from app.models.auth import User
from app.models.master import Material
from app.models.materials import MaterialLot
from app.models.warehouse import StockMovement
from app.services import warehouse as warehouse_svc

init_db()


def _make_user() -> User:
    db = SessionLocal()
    try:
        user = User(user_id=new_id(), username=f"u{new_id()[:8]}", password_hash="x",
                   full_name="Test", job_title="Test", role=Role.ADMIN.value,
                   allowed_views="*", permissions="*", scope_lines="*", scope_areas="*",
                   scope_qc="*", scope_warehouse="*")
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)
        return user
    finally:
        db.close()


def _make_lot(quantity: float, created_at) -> str:
    db = SessionLocal()
    try:
        mat = Material(material_id=new_id(), code=f"UNDOTS-MAT-{new_id()[:8]}", name="Vật tư test", uom="kg")
        db.add(mat)
        db.flush()
        lot = MaterialLot(lot_id=new_id(), lot_code=f"UNDOTS-LOT-{new_id()[:8]}", lot_year=created_at.year,
                          material_id=mat.material_id, quantity=quantity, uom="kg",
                          location="Kho công ty", created_at=created_at)
        db.add(lot)
        db.commit()
        return lot.lot_id
    finally:
        db.close()


def _get_movement_ts(movement_id: str):
    db = SessionLocal()
    try:
        return db.get(StockMovement, movement_id).ts
    finally:
        db.close()


def test_undo_issue_return_movement_reuses_original_backdated_ts():
    """undo_issue() phải ghi lại StockMovement("return") với ĐÚNG ts của giao dịch xuất gốc đang
    hoàn, không phải utcnow() lúc bấm hoàn tác."""
    user = _make_user()
    backdated = (utcnow() - timedelta(days=30)).replace(microsecond=0)
    lot_id = _make_lot(100.0, backdated - timedelta(days=1))

    db = SessionLocal()
    try:
        issued = warehouse_svc.issue(db, lot_id, 30.0, user, mode="tu_do", issued_at=backdated)
    finally:
        db.close()
    issue_ts = _get_movement_ts(issued["movement_id"])
    assert abs((issue_ts - backdated).total_seconds()) < 2

    db = SessionLocal()
    try:
        undone = warehouse_svc.undo_issue(db, issued["movement_id"], user)
    finally:
        db.close()
    return_ts = _get_movement_ts(undone["movement_id"])

    assert return_ts == issue_ts, (
        f"StockMovement('return') phải dùng ts={issue_ts!r} (ngày xuất gốc), không phải "
        f"{return_ts!r} (giờ hoàn tác thật) — nếu không, cặp xuất/hoàn trả không triệt tiêu nhau "
        "khi dựng lại tồn as-of giữa 2 mốc đó.")


def test_undo_issue_as_of_balance_correct_between_original_and_undo_date():
    """Chứng minh hệ quả thực tế: phần ĐÓNG GÓP vào tồn as-of từ đúng cặp xuất/hoàn này, tính tại
    1 mốc GIỮA ngày xuất gốc (đã khai lùi) và ngày hoàn tác thật (hôm nay), phải bằng 0 — vì cả
    xuất lẫn hoàn đều có ts=ngày xuất gốc, nên tính đến mốc này cả 2 đã "xảy ra" và triệt tiêu
    nhau. Lô test không có StockMovement("receipt") nào nên _lot_balances_as_of chỉ cộng dồn
    đúng delta của 2 giao dịch này (không có baseline 100kg để so, không cần thiết cho phép so
    sánh này)."""
    user = _make_user()
    backdated = (utcnow() - timedelta(days=30)).replace(microsecond=0)
    mid_point = backdated + timedelta(days=15)   # giữa ngày xuất gốc và hôm nay
    lot_id = _make_lot(100.0, backdated - timedelta(days=1))

    db = SessionLocal()
    try:
        issued = warehouse_svc.issue(db, lot_id, 30.0, user, mode="tu_do", issued_at=backdated)
        warehouse_svc.undo_issue(db, issued["movement_id"], user)
    finally:
        db.close()

    db = SessionLocal()
    try:
        balances, _ = warehouse_svc._lot_balances_as_of(db, mid_point)
    finally:
        db.close()
    assert balances.get(lot_id, 0.0) == pytest.approx(0.0), (
        f"Delta as-of giữa 2 mốc phải = 0 (xuất -30 + hoàn +30, cùng ts nên đã triệt tiêu), thực "
        f"tế {balances.get(lot_id, 0.0)} — nếu ra -30 nghĩa là 'hoàn' bị ghi ts=hôm nay (chưa tới "
        "mốc này), đúng bug đang vá.")


def test_return_stock_without_ts_still_defaults_to_now_for_manual_form():
    """Mirror hành vi CŨ cho lời gọi tay (routers/warehouse.py "Nhập hoàn kho", không truyền ts)
    — không được đổi khi thêm tham số `ts=None` mới."""
    user = _make_user()
    lot_id = _make_lot(50.0, utcnow() - timedelta(days=5))
    before = utcnow()
    db = SessionLocal()
    try:
        result = warehouse_svc.return_stock(db, lot_id, 10.0, user, reason="Hoàn tay, không ts")
    finally:
        db.close()
    after = utcnow()
    ts = _get_movement_ts(result["movement_id"])
    assert before - timedelta(seconds=2) <= ts <= after + timedelta(seconds=2)
