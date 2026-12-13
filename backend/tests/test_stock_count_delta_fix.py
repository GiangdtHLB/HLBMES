"""Audit code review 2026-12 (lỗi #5 - "ultrareview" CEO đọc được): post_count()/undo_count()
ghi ĐÈ thẳng MaterialLot.quantity (= counted_qty lúc chốt / = system_qty lúc hoàn tác) thay vì
cộng/trừ THEO DELTA. system_qty chỉ là ảnh chụp tồn lúc TẠO phiếu (create_count) — kiểm kê thực
tế có thể kéo dài nhiều ngày, trong lúc đó vẫn có thể có phiếu nhập/xuất/điều chuyển THẬT xảy ra
trên cùng lô. Ghi đè sẽ xóa mất (tạo "tồn ảo") đúng phần thay đổi THẬT đó.

Kịch bản xác nhận: lô 100kg lúc tạo phiếu (system_qty=100). Đếm thực tế thấy 95kg (hao hụt thật
5kg) -> counted_qty=95, diff=-5. Trước khi chốt, có 1 phiếu xuất THẬT 20kg (không liên quan kiểm
kê) -> tồn thật lúc này = 80kg. Chốt phiếu:
  - Pattern CŨ (ghi đè): lot.quantity = 95 -> xóa mất 20kg đã xuất thật, tồn ảo = 95 thay vì 75.
  - Pattern MỚI (delta, warehouse._adjust_lot_quantity_atomic): lot.quantity = 80 + (-5) = 75
    -> đúng thực tế.

undo_count có lỗi đối xứng y hệt (ghi đè về system_qty gốc) -> sửa bằng cách trừ lại ĐÚNG delta
đã cộng lúc post, không nhảy thẳng về mốc snapshot cũ.

File này test trực tiếp hàm service (KHÔNG qua HTTP/TestClient), theo cùng cách tiếp cận với
test_lot_quantity_atomic_fix.py."""

import os
import tempfile

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest

from app.common import Role, new_id, utcnow
from app.database import SessionLocal, init_db
from app.errors import DomainError
from app.models.auth import User
from app.models.master import Material
from app.models.materials import MaterialLot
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


def _make_lot(quantity: float) -> tuple[str, str]:
    db = SessionLocal()
    try:
        mat = Material(material_id=new_id(), code=f"SCDF-MAT-{new_id()[:8]}", name="Vật tư test", uom="kg")
        db.add(mat)
        db.flush()
        lot = MaterialLot(lot_id=new_id(), lot_code=f"SCDF-LOT-{new_id()[:8]}", lot_year=utcnow().year,
                          material_id=mat.material_id, quantity=quantity, uom="kg", created_at=utcnow())
        db.add(lot)
        db.commit()
        return lot.lot_id, mat.material_id
    finally:
        db.close()


def _get_quantity(lot_id: str) -> float:
    db = SessionLocal()
    try:
        return db.get(MaterialLot, lot_id).quantity
    finally:
        db.close()


def test_post_count_applies_delta_not_overwrite_when_interim_real_movement():
    """Kịch bản chính của lỗi #5 (xem docstring module)."""
    user = _make_user()
    lot_id, _ = _make_lot(100.0)
    db = SessionLocal()
    try:
        count = warehouse_svc.create_count(db, None, user)
    finally:
        db.close()

    # Đếm thực tế: thấy 95kg (hao hụt thật 5kg so với lúc tạo phiếu).
    line_id = None
    db = SessionLocal()
    try:
        from app.models.warehouse import StockCountLine
        line = db.execute(
            __import__("sqlalchemy").select(StockCountLine)
            .where(StockCountLine.count_id == count["count_id"],
                  StockCountLine.lot_id == lot_id)).scalars().one()
        line_id = line.line_id
        assert line.system_qty == pytest.approx(100.0)
    finally:
        db.close()

    db = SessionLocal()
    try:
        warehouse_svc.update_count_lines(db, count["count_id"],
                                         [{"line_id": line_id, "counted_qty": 95.0}], user)
    finally:
        db.close()

    # Phiếu xuất THẬT 20kg xảy ra TRƯỚC khi chốt phiếu kiểm kê (khoảng hở đang được vá).
    db = SessionLocal()
    try:
        lot = warehouse_svc._adjust_lot_quantity_atomic(db, lot_id, -20.0)
        db.commit()
        assert lot.quantity == pytest.approx(80.0)
    finally:
        db.close()

    db = SessionLocal()
    try:
        warehouse_svc.post_count(db, count["count_id"], user)
    finally:
        db.close()

    # Đúng: 80 (tồn thật sau khi xuất) + (-5) (chênh lệch kiểm kê) = 75. KHÔNG phải 95 (ghi đè cũ).
    assert _get_quantity(lot_id) == pytest.approx(75.0)


def test_post_count_no_interim_movement_behaves_like_before():
    """Không có phiếu thật xen giữa -> kết quả giống hệt hành vi cũ (diff cộng vào system_qty)."""
    user = _make_user()
    lot_id, _ = _make_lot(100.0)
    db = SessionLocal()
    try:
        count = warehouse_svc.create_count(db, None, user)
        from app.models.warehouse import StockCountLine
        line = db.execute(
            __import__("sqlalchemy").select(StockCountLine)
            .where(StockCountLine.count_id == count["count_id"],
                  StockCountLine.lot_id == lot_id)).scalars().one()
        line_id = line.line_id
    finally:
        db.close()

    db = SessionLocal()
    try:
        warehouse_svc.update_count_lines(db, count["count_id"],
                                         [{"line_id": line_id, "counted_qty": 95.0}], user)
    finally:
        db.close()

    db = SessionLocal()
    try:
        warehouse_svc.post_count(db, count["count_id"], user)
    finally:
        db.close()

    assert _get_quantity(lot_id) == pytest.approx(95.0)


def test_undo_count_reverses_exact_delta_not_reset_to_stale_system_qty():
    """undo_count phải trừ lại ĐÚNG phần delta vừa cộng lúc post, không nhảy thẳng về system_qty
    gốc (vốn có thể đã lỗi thời nếu có phiếu thật xen giữa create_count và post_count)."""
    user = _make_user()
    lot_id, _ = _make_lot(100.0)
    db = SessionLocal()
    try:
        count = warehouse_svc.create_count(db, None, user)
        from app.models.warehouse import StockCountLine
        line = db.execute(
            __import__("sqlalchemy").select(StockCountLine)
            .where(StockCountLine.count_id == count["count_id"],
                  StockCountLine.lot_id == lot_id)).scalars().one()
        line_id = line.line_id
    finally:
        db.close()

    db = SessionLocal()
    try:
        warehouse_svc.update_count_lines(db, count["count_id"],
                                         [{"line_id": line_id, "counted_qty": 95.0}], user)
    finally:
        db.close()

    # Phiếu xuất thật 20kg TRƯỚC khi chốt (giữa tạo phiếu và chốt phiếu).
    db = SessionLocal()
    try:
        warehouse_svc._adjust_lot_quantity_atomic(db, lot_id, -20.0)
        db.commit()
    finally:
        db.close()

    db = SessionLocal()
    try:
        warehouse_svc.post_count(db, count["count_id"], user)
    finally:
        db.close()
    assert _get_quantity(lot_id) == pytest.approx(75.0)  # 80 + (-5)

    # Hoàn tác NGAY (không có phiếu thật nào xảy ra sau khi chốt) -> phải quay lại đúng 80
    # (tồn thật trước lúc chốt), KHÔNG phải 100 (system_qty gốc, đã lỗi thời).
    db = SessionLocal()
    try:
        warehouse_svc.undo_count(db, count["count_id"], user)
    finally:
        db.close()
    assert _get_quantity(lot_id) == pytest.approx(80.0), (
        "Hoàn tác phải trừ lại đúng delta (-5) đã cộng lúc post (75 - (-5) = 80), "
        "không ghi đè về system_qty gốc (100) vốn đã lỗi thời do phiếu xuất thật xen giữa.")


def test_undo_count_still_blocked_by_real_movement_after_posted():
    """Giữ nguyên hành vi chặn cứng hiện có: không cho hoàn tác nếu có phiếu thật xảy ra SAU khi
    đã chốt phiếu kiểm kê (bảo vệ không đổi, độc lập với fix delta)."""
    user = _make_user()
    lot_id, _ = _make_lot(100.0)
    db = SessionLocal()
    try:
        count = warehouse_svc.create_count(db, None, user)
        from app.models.warehouse import StockCountLine
        line = db.execute(
            __import__("sqlalchemy").select(StockCountLine)
            .where(StockCountLine.count_id == count["count_id"],
                  StockCountLine.lot_id == lot_id)).scalars().one()
        line_id = line.line_id
    finally:
        db.close()

    db = SessionLocal()
    try:
        warehouse_svc.update_count_lines(db, count["count_id"],
                                         [{"line_id": line_id, "counted_qty": 95.0}], user)
    finally:
        db.close()

    db = SessionLocal()
    try:
        warehouse_svc.post_count(db, count["count_id"], user)
    finally:
        db.close()

    # Phiếu xuất THẬT xảy ra SAU khi chốt phiếu kiểm kê — phải ghi StockMovement thật (không chỉ
    # đổi quantity) để khớp đúng điều kiện chặn của undo_count (đếm StockMovement, không phải so
    # sánh quantity).
    db = SessionLocal()
    try:
        from app.models.warehouse import StockMovement
        lot = db.get(MaterialLot, lot_id)
        db.add(StockMovement(movement_id=new_id(), movement_type="issue", material_id=lot.material_id,
                             lot_id=lot_id, lot_code=lot.lot_code, quantity=10.0, uom=lot.uom,
                             actor=user.username, ts=utcnow(), created_at=utcnow(),
                             location_from=lot.location))
        lot.quantity = lot.quantity - 10.0
        db.commit()
    finally:
        db.close()

    db = SessionLocal()
    try:
        with pytest.raises(DomainError):
            warehouse_svc.undo_count(db, count["count_id"], user)
        db.rollback()
    finally:
        db.close()
