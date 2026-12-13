"""Rà soát 2026-12, lỗi #11 "ultrareview" (CEO đọc được): _update_material_usage_qty
(batch_pipeline.py) — sửa số lượng 1 dòng NVL đã dùng (Lọc/Chiết) — kiểm tồn TRƯỚC khi hoàn bằng
tồn HIỆN TẠI của lô (`lot.quantity`), trong khi bước xuất lại sau đó dùng issued_at=u.supply_date
(ngày CŨ) nên warehouse.issue() tự kiểm theo tồn AS-OF ngày đó (`_lot_balances_as_of`) — 1 số dư
khác, ĐỘC LẬP, có thể THẤP hơn dù tồn hiện tại đang thừa (VD có Kiểm kê định kỳ cộng thêm tồn SAU
supply_date). Trước khi vá: check tồn hiện tại qua được -> undo_issue() đã tự commit() hoàn giao
dịch CŨ (đặt StockMovement.reversed=True) -> issue() xuất lại mới raise ở check as-of -> nhưng
u.quantity/u.movement_id (Python) CHƯA kịp cập nhật vì code chỉ gán SAU khi issue() trả về thành
công -> lần sửa tiếp theo gọi lại undo_issue() trên CÙNG movement_id đã reversed -> dính guard
"Giao dịch này đã được hoàn lại trước đó." (strict=True) -> KẸT VĨNH VIỄN, không sửa lại được nữa
kể cả giữ nguyên số lượng cũ.

Kịch bản dựng: lô 100kg nhận lúc T0 -> xuất 90kg lúc T1 (=supply_date của dòng usage, còn 10kg)
-> Kiểm kê định kỳ lúc T2 (SAU T1) cộng thêm 80kg (tồn hiện tại thành 90kg, nhưng tồn AS-OF T1
vẫn chỉ 10kg — khoản cộng thêm này KHÔNG nằm trong lịch sử tính đến T1). Sửa dòng dùng từ 90kg
lên 150kg: tồn HIỆN TẠI đủ (90 hiện tại + 90 trả lại = 180 >= 150) nhưng tồn AS-OF T1 không đủ
(10 as-of + 90 trả lại = 100 < 150).

Test xác nhận: SAU khi vá, yêu cầu vượt quá tồn as-of bị chặn NGAY — TRƯỚC khi đụng undo_issue
(movement cũ không bị đánh dấu reversed, u.quantity không đổi) — nên không bao giờ rơi vào trạng
thái kẹt, và dòng vẫn sửa lại được bình thường sau đó bằng 1 số lượng hợp lệ."""

import os
import tempfile

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

from datetime import timedelta

import pytest

from app.common import Role, new_id, utcnow
from app.database import SessionLocal, init_db
from app.errors import DomainError
from app.models.auth import User
from app.models.batch_pipeline import BatchPackLotMaterialUsage
from app.models.master import Material
from app.models.materials import MaterialLot
from app.models.warehouse import StockMovement
from app.services import batch_pipeline as batch_pipeline_svc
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


def _make_material() -> str:
    db = SessionLocal()
    try:
        mat = Material(material_id=new_id(), code=f"ASOF-MAT-{new_id()[:8]}", name="Vật tư test", uom="kg")
        db.add(mat)
        db.commit()
        return mat.material_id
    finally:
        db.close()


def _build_scenario(db, user, material_id):
    """Lô 100kg nhận lúc T0 -> xuất 90kg lúc T1 (supply_date) -> Kiểm kê lúc T2 (> T1) cộng thêm
    80kg -> trả về dòng BatchPackLotMaterialUsage `u` (quantity=90, movement_id=xuất lúc T1)."""
    t0 = utcnow() - timedelta(days=10)
    t1 = utcnow() - timedelta(days=5)
    t2 = utcnow() - timedelta(days=1)
    lot = MaterialLot(lot_id=new_id(), lot_code=f"ASOF-LOT-{new_id()[:8]}", lot_year=utcnow().year,
                      material_id=material_id, quantity=100.0, uom="kg", location="Kho phân xưởng",
                      created_at=t0)
    db.add(lot)
    db.flush()
    warehouse_svc._move(db, "receipt", lot, 100.0, user, ts=t0, location_to=lot.location)
    db.commit()

    result = warehouse_svc.issue(db, lot.lot_id, 90.0, user, mode="tu_do", reason="test",
                                 ref_doc="test", skip_perm_check=True, issued_at=t1)
    db.refresh(lot)
    assert lot.quantity == pytest.approx(10.0)

    # Kiểm kê định kỳ SAU supply_date cộng thêm 80kg — KHÔNG nằm trong lịch sử tính đến T1.
    warehouse_svc._move(db, "adjust", lot, 80.0, user, ts=t2, location_to=lot.location)
    lot = warehouse_svc._adjust_lot_quantity_atomic(db, lot.lot_id, 80.0)
    db.commit()
    assert lot.quantity == pytest.approx(90.0)

    u = BatchPackLotMaterialUsage(usage_id=new_id(), pack_lot_id=new_id(), lot_id=lot.lot_id,
                                  movement_id=result["movement_id"], material_name="Vật tư test",
                                  lot_pm=lot.lot_code, lot_date=lot.created_at, supply_date=t1,
                                  fifo_ok=True, quantity=90.0, uom="kg", created_at=utcnow(),
                                  created_by=user.username)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_asof_insufficient_blocked_before_touching_undo_then_still_editable():
    """Tồn hiện tại thừa (180) nhưng tồn as-of supply_date không đủ (100) cho 150kg -> phải bị
    chặn NGAY, KHÔNG đụng tới undo_issue (movement cũ chưa bị đánh dấu reversed, u không đổi) ->
    và dòng vẫn sửa lại được bình thường sau đó (không kẹt)."""
    db = SessionLocal()
    try:
        user = _make_user()
        material_id = _make_material()
        u = _build_scenario(db, user, material_id)
        old_movement_id = u.movement_id

        with pytest.raises(DomainError):
            batch_pipeline_svc._update_material_usage_qty(db, u, 150.0, "test sửa", user)

        db.refresh(u)
        assert u.quantity == pytest.approx(90.0)
        assert u.movement_id == old_movement_id
        old_mv = db.get(StockMovement, old_movement_id)
        assert old_mv.reversed is False, "undo_issue() không được đụng tới khi check as-of đã chặn trước"

        lot = db.get(MaterialLot, u.lot_id)
        assert lot.quantity == pytest.approx(90.0), "tồn kho không bị động tới khi bị chặn trước"

        # Không kẹt: sửa lại với số lượng hợp lệ (trong tồn as-of) vẫn hoạt động bình thường.
        result = batch_pipeline_svc._update_material_usage_qty(db, u, 95.0, "test sửa hợp lệ", user)
        db.commit()
        assert result["changed"] is True
        assert result["quantity"] == pytest.approx(95.0)
        db.refresh(u)
        assert u.quantity == pytest.approx(95.0)
    finally:
        db.close()


def test_asof_sufficient_edit_still_succeeds_normally():
    """Edit trong đúng tồn as-of (100) vẫn hoạt động bình thường — fix không chặn nhầm trường
    hợp hợp lệ."""
    db = SessionLocal()
    try:
        user = _make_user()
        material_id = _make_material()
        u = _build_scenario(db, user, material_id)

        result = batch_pipeline_svc._update_material_usage_qty(db, u, 100.0, "test sửa", user)
        db.commit()
        assert result["changed"] is True
        assert result["quantity"] == pytest.approx(100.0)

        lot = db.get(MaterialLot, u.lot_id)
        assert lot.quantity == pytest.approx(80.0)  # 90 hiện tại + 90 trả lại - 100 xuất lại
    finally:
        db.close()
