"""Rà soát 2026-12, lỗi #13 "ultrareview" (CEO đọc được): wms.py::_build_pallet trước đây tự
db.commit() RIÊNG mỗi lần gọi, trong khi release_pack_lot_to_wms() (batch_pipeline.py) gọi hàm
này NHIỀU LẦN trong 1 vòng lặp để tạo nhiều pallet cho 1 lần duyệt (tối đa 500 pallet/lần). Mã
pallet/case chỉ có new_id()[:4] (16 bit = 65.536 giá trị/ngày) — xác suất trùng ở quy mô
~150-500 pallet/ngày (nghịch lý ngày sinh nhật) đáng kể (~16-85%). Nếu pallet #k trùng mã, commit
RIÊNG của #k raise IntegrityError — nhưng pallet #1..k-1 đã commit XONG RỒI (ghi cứng), kẹt vĩnh
viễn ở status="building" (chưa kịp gán location/chuyển "stored" vì đoạn đó nằm NGOÀI hàm, chạy
SAU mỗi lần gọi) — pallet mồ côi, tồn kho thành phẩm tăng ảo.

Vá: _build_pallet chỉ flush() (collision lộ ra NGAY, trước khi bất kỳ gì commit), người gọi tự
commit() đúng 1 lần cho cả vòng lặp (all-or-nothing) — collision giữa chừng rollback SẠCH toàn
bộ batch, không còn pallet mồ côi nào sống sót. Đồng thời tăng entropy mã (new_id()[:8], 32 bit)
để giảm xác suất va chạm thật xuống mức không đáng kể.

Test buộc va chạm CÓ CHỦ Đ TÍNH (monkeypatch new_id trả cố định 1 giá trị) để không phụ thuộc
may rủi — mirror đúng cách release_pack_lot_to_wms() gọi _build_pallet nhiều lần rồi mới commit
1 lần."""

import os
import tempfile

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.common import Role, new_id
from app.database import SessionLocal, init_db
from app.models.auth import User
from app.models.wms import Pallet
from app.services import wms as wms_svc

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


def test_colliding_pallet_in_batch_rolls_back_everything_no_orphan(monkeypatch):
    """2 pallet tạo trong CÙNG 1 vòng lặp (mirror release_pack_lot_to_wms) — buộc TRÙNG MÃ
    PALLET có chủ đích (không phụ thuộc may rủi của new_id()[:8] thật) bằng cách monkeypatch
    new_id() trả về chuỗi LUÔN CÓ 8 KÝ TỰ ĐẦU GIỐNG NHAU (đúng phần dùng để sinh `stamp`/
    pallet_code) nhưng PHẦN ĐUÔI khác nhau mỗi lần gọi (giữ pallet_id/case_id trong CÙNG 1 lần
    tạo 1 pallet vẫn duy nhất, không vô tình đụng lỗi khác). Pallet #2 phải va đúng
    pallet_code (không phải case_id) ngay ở flush() đầu hàm (đã có sẵn từ trước, không đổi) —
    SAU KHI rollback, pallet #1 (đã flush "thành công" trước khi #2 khiến cả batch raise) KHÔNG
    được tồn tại trong DB (không còn mồ côi nào sống sót qua collision, đúng all-or-nothing)."""
    db = SessionLocal()
    try:
        user = _make_user()
        counter = {"n": 0}
        def _fake_new_id():
            counter["n"] += 1
            return f"aaaaaaaa-bbbb-cccc-dddd-{counter['n']:012d}"  # 8 ký tự đầu luôn "aaaaaaaa"
        monkeypatch.setattr(wms_svc, "new_id", _fake_new_id)

        pallets = []
        with pytest.raises(IntegrityError) as exc_info:
            for _ in range(2):
                pallets.append(wms_svc._build_pallet(
                    db, {"product": "SKU-TEST", "lot_code": "LOT-TEST", "case_count": 3,
                         "units_per_case": 24}, user, source="production"))
            db.commit()
        assert "pallet" in str(exc_info.value).lower()  # va ở pallet_code, KHÔNG phải case_id
        db.rollback()

        # Không pallet nào (kể cả #1, đã flush "thành công" trước khi #2 làm cả batch raise)
        # sống sót sau rollback — đúng all-or-nothing, không còn mồ côi.
        remaining = db.execute(select(Pallet).where(Pallet.lot_code == "LOT-TEST")).scalars().all()
        assert remaining == []
    finally:
        db.close()


def test_normal_batch_of_pallets_still_commits_together():
    """Không va chạm: vẫn tạo được nhiều pallet trong 1 vòng lặp + 1 commit cuối như cũ (không
    đổi hành vi đường thường)."""
    db = SessionLocal()
    try:
        user = _make_user()
        pallets = []
        for _ in range(3):
            pallets.append(wms_svc._build_pallet(
                db, {"product": "SKU-OK", "lot_code": "LOT-OK", "case_count": 2,
                     "units_per_case": 24}, user, source="production"))
        db.commit()

        codes = {p.pallet_code for p in pallets}
        assert len(codes) == 3  # 3 mã khác nhau, không trùng
        for p in pallets:
            found = db.get(Pallet, p.pallet_id)
            assert found is not None
            assert found.status == "building"
    finally:
        db.close()


def test_manual_build_pallet_still_commits_on_its_own():
    """build_pallet() (đường thủ công, gọi lẻ 1 pallet) phải TỰ commit — không còn dựa vào
    _build_pallet() commit hộ như trước."""
    db = SessionLocal()
    try:
        user = _make_user()
        pallet = wms_svc.build_pallet(db, {"product": "SKU-MANUAL", "lot_code": "LOT-MANUAL",
                                          "case_count": 1, "units_per_case": 24}, user)
        db2 = SessionLocal()
        try:
            found = db2.get(Pallet, pallet.pallet_id)
            assert found is not None, "build_pallet() phải tự commit — pallet phải thấy được từ session KHÁC"
        finally:
            db2.close()
    finally:
        db.close()
