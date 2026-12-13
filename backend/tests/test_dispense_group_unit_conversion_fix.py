"""Rà soát 2026-12, lỗi #12 "ultrareview" (CEO đọc được): dispense.py::_plan_consume — khi dòng
BOM khai theo 1 Nhóm vật tư thay thế (MaterialAltGroup, VD đúng ví dụ trong docstring model
"Malt Úc" = "Malt Úc rời" (uom=kg) + "Malt Úc bao" (uom=bao, alt_uom=kg, alt_uom_ratio=số kg/
bao)) — _workshop_fefo_lots/_fefo_lots gộp lô của MỌI thành viên vào CHUNG 1 hàng đợi FEFO,
nhưng `remaining` (số lượng cần, theo ĐƠN VỊ CỦA NHÓM — MaterialAltGroup.unit, khớp Định mức
BOM) trước đây bị so/trừ THẲNG với `lot.quantity` (theo uom RIÊNG của material đó) mà KHÔNG quy
đổi — sai lệch đúng bằng alt_uom_ratio lần nếu FEFO chọn trúng lô 1 thành viên khác uom với
nhóm. Tầng hiển thị/validate (brew_order.py::_line_stock/_convert_member_qty) đã quy đổi đúng
từ trước; _plan_consume (tầng LẬP KẾ HOẠCH CẤP LIỆU THẬT) thì chưa.

Test dựng: nhóm "MALT-UC-TEST" (unit=kg) gồm 2 thành viên — "rời" (uom=kg, lô FIFO trước, còn
5kg) và "bao" (uom=bao, alt_uom=kg, alt_uom_ratio=25 tức 1 bao=25kg, lô FIFO sau, còn 10 bao =
250kg quy đổi). Yêu cầu cấp 30kg: 5kg lấy từ lô "rời" (còn thiếu 25kg) + ĐÚNG 1 bao (=25kg) từ
lô "bao" — tổng vừa đủ 30kg, còn thừa 9 bao (225kg) KHÔNG bị động tới.

Trước khi vá: so/trừ thẳng không quy đổi sẽ coi 10 (số bao) chỉ là 10kg → tưởng tổng chỉ có
5+10=15kg trong khi tồn THẬT là 5+250=255kg → raise nhầm "không đủ lô khả dụng... thiếu 15kg"."""

import os
import tempfile
from datetime import timedelta

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest

from app.common import LotStatus, new_id, utcnow
from app.database import SessionLocal, init_db
from app.errors import DomainError
from app.models.master import Material, MaterialAltGroup
from app.models.materials import MaterialLot
from app.services import dispense as dispense_svc

init_db()


def _make_material(uom: str, alt_uom: str = None, alt_uom_ratio: float = None) -> Material:
    db = SessionLocal()
    try:
        mat = Material(material_id=new_id(), code=f"UNITFIX-MAT-{new_id()[:8]}", name="Vật tư test",
                       uom=uom, alt_uom=alt_uom, alt_uom_ratio=alt_uom_ratio)
        db.add(mat)
        db.commit()
        db.refresh(mat)
        db.expunge(mat)
        return mat
    finally:
        db.close()


def _make_group(unit: str, member_ids: list) -> MaterialAltGroup:
    db = SessionLocal()
    try:
        g = MaterialAltGroup(group_id=new_id(), code=f"UNITFIX-GRP-{new_id()[:8]}", name="Malt test",
                             unit=unit, member_material_ids=member_ids)
        db.add(g)
        db.commit()
        db.refresh(g)
        db.expunge(g)
        return g
    finally:
        db.close()


def _make_lot(material_id: str, quantity: float, uom: str, created_at) -> str:
    db = SessionLocal()
    try:
        lot = MaterialLot(lot_id=new_id(), lot_code=f"UNITFIX-LOT-{new_id()[:8]}", lot_year=utcnow().year,
                          material_id=material_id, quantity=quantity, uom=uom, location="Kho phân xưởng",
                          status=LotStatus.AVAILABLE.value, created_at=created_at)
        db.add(lot)
        db.commit()
        return lot.lot_id
    finally:
        db.close()


def _build_scenario():
    """Nhóm "Malt Úc" (unit=kg): "rời" (kg, lô FIFO trước, 5kg) + "bao" (bao, alt_uom=kg,
    alt_uom_ratio=25, lô FIFO sau, 10 bao = 250kg quy đổi)."""
    roi = _make_material(uom="kg")
    bao = _make_material(uom="bao", alt_uom="kg", alt_uom_ratio=25.0)
    group = _make_group(unit="kg", member_ids=[roi.material_id, bao.material_id])
    t0 = utcnow()
    t1 = t0 + timedelta(seconds=1)
    lot_roi = _make_lot(roi.material_id, 5.0, "kg", t0)     # FIFO trước — created_at sớm hơn
    lot_bao = _make_lot(bao.material_id, 10.0, "bao", t1)   # FIFO sau
    return group, roi, bao, lot_roi, lot_bao


def test_group_fefo_converts_units_before_comparing_to_remaining():
    db = SessionLocal()
    try:
        group, roi, bao, lot_roi, lot_bao = _build_scenario()

        plan, fifo_ok = dispense_svc._plan_consume(db, group.code, 30.0)

        assert fifo_ok is True
        by_lot = {lot.lot_id: take for lot, take in plan}
        assert by_lot[lot_roi] == pytest.approx(5.0)       # hết sạch lô "rời" (5kg)
        assert by_lot[lot_bao] == pytest.approx(1.0)       # ĐÚNG 1 bao (= 25kg) từ lô "bao", không phải 10
    finally:
        db.close()


def test_group_fefo_does_not_touch_more_bao_than_needed():
    """Yêu cầu nhỏ hơn 1 kg lẻ: 6kg chỉ cần 1kg từ lô "bao" (lô "rời" 5kg lấy hết trước) —
    không được quy tròn lên nguyên 1 bao rồi lấy dư."""
    db = SessionLocal()
    try:
        group, roi, bao, lot_roi, lot_bao = _build_scenario()

        plan, fifo_ok = dispense_svc._plan_consume(db, group.code, 6.0)

        by_lot = {lot.lot_id: take for lot, take in plan}
        assert by_lot[lot_roi] == pytest.approx(5.0)
        assert by_lot[lot_bao] == pytest.approx(1.0 / 25.0)   # 1kg quy đổi ngược = 0.04 bao
    finally:
        db.close()


def test_group_fefo_raises_when_truly_insufficient_even_after_conversion():
    """255kg là ĐÚNG tổng tồn thật (5kg + 10 bao*25kg) — yêu cầu vượt quá (300kg) vẫn phải bị
    chặn đúng (không phải vì tính sai đơn vị, mà vì thật sự không đủ)."""
    db = SessionLocal()
    try:
        group, roi, bao, lot_roi, lot_bao = _build_scenario()

        with pytest.raises(DomainError):
            dispense_svc._plan_consume(db, group.code, 300.0)
    finally:
        db.close()
