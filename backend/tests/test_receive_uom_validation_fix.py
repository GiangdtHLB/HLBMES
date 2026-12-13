"""Rà soát 2026-12, lỗi #15 "ultrareview" (CEO đọc được): warehouse.py::receive() nhánh TẠO LÔ
MỚI nhận thẳng `uom=payload.get("uom", "kg")` KHÔNG kiểm tra gì — frontend hiện readonly ở mọi
màn hình nhập tay (ép khớp Material.uom) và Excel import hardcode uom=material.uom, nhưng đó chỉ
là ràng buộc UI; gọi thẳng POST /api/warehouse/receive với `uom` tuỳ ý (ai có quyền
"warehouse.receive" — vai trò thủ kho, THẤP hơn quyền tạo mã lô của lỗi #6) vẫn lưu được `uom` đó
vĩnh viễn vào MaterialLot.uom, bung ra ở 19 màn hình hiển thị thẳng không esc() (xem app.js, đã
vá riêng ở lỗi #15 phần frontend) — Stored XSS.

Vá: khi material_id xác định được 1 Material thật, `uom` gửi lên PHẢI khớp Material.uom — raise
DomainError nếu không, thay vì tin thẳng request."""

import os
import tempfile

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest

from app.common import Role, new_id
from app.database import SessionLocal, init_db
from app.errors import DomainError
from app.models.auth import User
from app.models.master import Material
from app.services import warehouse as warehouse_svc

init_db()


def _make_user() -> User:
    db = SessionLocal()
    try:
        user = User(user_id=new_id(), username=f"u{new_id()[:8]}", password_hash="x",
                   full_name="Test", job_title="Test", role=Role.OPERATOR.value,
                   allowed_views="*", permissions="*", scope_lines="*", scope_areas="*",
                   scope_qc="*", scope_warehouse="*")
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)
        return user
    finally:
        db.close()


def _make_material(uom: str) -> Material:
    db = SessionLocal()
    try:
        mat = Material(material_id=new_id(), code=f"UOMFIX-MAT-{new_id()[:8]}", name="Vat tu test", uom=uom)
        db.add(mat)
        db.commit()
        db.refresh(mat)
        db.expunge(mat)
        return mat
    finally:
        db.close()


def test_receive_rejects_uom_mismatching_material():
    """`uom` gửi lên KHÁC Material.uom đã khai báo (VD do request chỉnh tay/giả mạo) phải bị
    chặn — kể cả khi giá trị trông như payload tấn công (chuỗi chứa thẻ HTML/script), vì đây
    chính là đường Stored XSS thật của lỗi #15: material.uom nhập kg nhưng request gửi "bao"
    (hợp lệ nhưng sai) hoặc thẳng mã độc đều phải bị raise như nhau."""
    db = SessionLocal()
    try:
        user = _make_user()
        mat = _make_material(uom="kg")

        with pytest.raises(DomainError, match="không khớp đơn vị"):
            warehouse_svc.receive(db, {"material_id": mat.material_id, "quantity": 10.0,
                                       "uom": "bao", "location": "Kho công ty"}, user)

        with pytest.raises(DomainError, match="không khớp đơn vị"):
            warehouse_svc.receive(db, {"material_id": mat.material_id, "quantity": 10.0,
                                       "uom": '<img src=x onerror=alert(1)>',
                                       "location": "Kho công ty"}, user)

        # Không lô nào được tạo ra từ 2 lần gọi bị chặn ở trên.
        from sqlalchemy import select
        from app.models.materials import MaterialLot
        remaining = db.execute(select(MaterialLot).where(
            MaterialLot.material_id == mat.material_id)).scalars().all()
        assert remaining == []
    finally:
        db.close()


def test_receive_succeeds_when_uom_matches_material():
    """Đường thường (uom khớp Material.uom, đúng như frontend readonly/Excel import vẫn làm từ
    trước) KHÔNG bị ảnh hưởng — vẫn tạo lô bình thường."""
    db = SessionLocal()
    try:
        user = _make_user()
        mat = _make_material(uom="kg")

        result = warehouse_svc.receive(db, {"material_id": mat.material_id, "quantity": 10.0,
                                            "uom": "kg", "location": "Kho công ty"}, user)

        assert result["uom"] == "kg"
        assert result["on_hand"] == 10.0
    finally:
        db.close()


def test_receive_without_uom_still_defaults_normally():
    """Không truyền `uom` (mặc định "kg" như hành vi cũ) vẫn phải qua được nếu Material.uom
    cũng là "kg" — không phá hành vi mặc định hiện có."""
    db = SessionLocal()
    try:
        user = _make_user()
        mat = _make_material(uom="kg")

        result = warehouse_svc.receive(db, {"material_id": mat.material_id, "quantity": 5.0,
                                            "location": "Kho công ty"}, user)

        assert result["uom"] == "kg"
    finally:
        db.close()
