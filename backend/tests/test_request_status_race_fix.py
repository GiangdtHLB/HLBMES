"""Audit code review 2026-12 (lỗi #10 - "ultrareview" CEO đọc được): approve_sang_ngang (và
tương tự — approve_transfer_px_request/approve_transfer_kcpx_request/fulfill_request_line/
undo_transfer_px_request/undo_transfer_kcpx_request/undo_sang_ngang/undo_count) đọc trạng thái
đề nghị/phiếu bằng db.get() thường, không khóa — bấm "Duyệt"/"Xuất dòng này"/"Hoàn tác" 2 lần gần
như đồng thời (hoặc 2 người) đều có thể qua được check status rồi cùng chuyển/trừ kho, dư 1 lần
xử lý cho cùng 1 đề nghị/phiếu (cùng gốc với lỗi #1).

Report tự gợi ý 2 cách sửa: (1) with_for_update() trước khi check status, hoặc (2) UPDATE ...
WHERE status=<cũ> kiểm rowcount. Thử cách (1) trước (đã dùng sẵn nhiều nơi khác trong code, vd
approve_filter_lot) nhưng phát hiện KHÔNG có tác dụng thật trên dialect SQL Server của SQLAlchemy
— MSSQLCompiler.for_update_clause() luôn trả chuỗi rỗng, xác nhận độc lập bằng cách compile câu
lệnh dưới mssql.dialect() so với sqlite.dialect()/postgresql.dialect() — ĐÚNG hệt phát hiện đã ghi
ở warehouse._lock_lot cho lỗi #1. Chuyển hẳn sang cách (2): 1 UPDATE nguyên tử trên chính cột
status, kiểm rowcount, mirror warehouse._adjust_lot_quantity_atomic — tuần tự hoá đúng ở cấp DB
bất kể dialect/driver có hỗ trợ lock dòng thật hay không.

Mỗi test mô phỏng ĐÚNG race thật (không phải gọi tuần tự rồi assert lỗi — cách đó cũng "pass" cả
trên code CHƯA sửa, vì lúc luồng B gọi thì luồng A coi như đã xong hẳn, không còn race nữa).
Kỹ thuật (mirror ĐÚNG test_concurrent_decrements_do_not_lose_an_update của lỗi #1): luồng A chạy
hàm thật tới NGAY TRƯỚC commit (UPDATE nguyên tử chốt trạng thái đã execute() nhưng CHƯA commit),
dừng ở đó (time.sleep ngắn, KHÔNG phụ thuộc tín hiệu từ B — tránh deadlock giữa 2 luồng) rồi mới
commit; luồng B được thả ra NGAY SAU KHI A đã tới điểm dừng (đã "qua" check status y hệt A, vì cả
2 đều đọc status TRƯỚC khi A kịp ghi) và gọi lại ĐÚNG hàm đó — UPDATE nguyên tử của B bị CHẶN GHI
(khóa ở cấp DB, không phụ thuộc with_for_update()) cho tới khi A commit xong, rồi B đọc lại WHERE
trên dữ liệu MỚI (đã đổi status) → rowcount=0 → B bị chặn bằng DomainError. Xác nhận CHỈ 1 trong 2
luồng thành công, và trạng thái/tồn kho cuối cùng phản ánh ĐÚNG 1 lần xử lý (không bị chuyển/trừ
đúp)."""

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
from sqlalchemy import select

from app.common import Role, new_id, utcnow
from app.database import SessionLocal, init_db
from app.errors import DomainError
from app.models.auth import User
from app.models.master import Material
from app.models.materials import MaterialLocation, MaterialLot
from app.models.warehouse import (MaterialRequest, MaterialRequestLine, SangNgangRequest,
                                  StockCount, StockCountLine, StockMovement, TransferKcPxRequest,
                                  TransferPxRequest)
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
        mat = Material(material_id=new_id(), code=f"RACE-MAT-{new_id()[:8]}", name="Vật tư test", uom="kg")
        db.add(mat)
        db.commit()
        return mat.material_id
    finally:
        db.close()


def _make_lot(material_id: str, quantity: float, location: str) -> str:
    db = SessionLocal()
    try:
        lot = MaterialLot(lot_id=new_id(), lot_code=f"RACE-LOT-{new_id()[:8]}", lot_year=utcnow().year,
                          material_id=material_id, quantity=quantity, uom="kg", location=location,
                          created_at=utcnow())
        db.add(lot)
        db.commit()
        return lot.lot_id
    finally:
        db.close()


def _get(model, pk):
    db = SessionLocal()
    try:
        return db.get(model, pk)
    finally:
        db.close()


def _count_movements(lot_id: str, mode: str) -> int:
    db = SessionLocal()
    try:
        return len(db.execute(select(StockMovement).where(
            StockMovement.lot_id == lot_id, StockMovement.mode == mode)).scalars().all())
    finally:
        db.close()


_HOLD_SECONDS = 0.4


def _hold_open_once(monkeypatch, fn_name: str, paused: threading.Event):
    """Monkeypatch `warehouse_svc.<fn_name>`: lần gọi ĐẦU TIÊN chạy hàm GỐC xong rồi mới báo hiệu
    `paused` và time.sleep(_HOLD_SECONDS) — mô phỏng luồng A đã execute() xong UPDATE nguyên tử
    chốt trạng thái (chưa commit) rồi "khựng" lại 1 chút TRƯỚC khi commit thật (giữ khóa ghi ở cấp
    DB mở trong lúc đó). Cố tình KHÔNG đợi tín hiệu từ luồng B (tránh deadlock: B có thể bị chính
    DB chặn ghi bên trong `db.execute()`, không kịp gửi tín hiệu nào cho A) — mirror đúng
    test_concurrent_decrements_do_not_lose_an_update (lỗi #1) dùng time.sleep thay vì event 2
    chiều. Lần gọi THỨ 2 trở đi (nội bộ hàm gốc tự gọi record_audit lần nữa, hoặc luồng B) chạy
    thẳng như bình thường, không bị chặn/sleep."""
    original = getattr(warehouse_svc, fn_name)
    state = {"done": False}

    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs)
        if not state["done"]:
            state["done"] = True
            paused.set()
            time.sleep(_HOLD_SECONDS)
        return result

    monkeypatch.setattr(warehouse_svc, fn_name, wrapper)


def _run_race(monkeypatch, call_fn):
    """Chạy `call_fn(db)` đồng thời trên 2 luồng A/B (mỗi luồng tự mở 1 DB session riêng). Luồng A
    được "giữ khóa mở" ngay sau khi UPDATE nguyên tử chốt trạng thái của nó đã execute() (xem
    _hold_open_once, hook trên `record_audit` — gọi ngay trước commit ở MỌI hàm đang test). Luồng
    B chỉ bắt đầu SAU KHI A đã tới điểm giữ khóa đó (đảm bảo B cũng đọc status TRƯỚC khi A kịp
    commit — đúng điều kiện race) rồi gọi lại ĐÚNG hàm đó; UPDATE nguyên tử của B sẽ bị chặn ghi ở
    cấp DB cho tới khi A commit, sau đó B đọc lại WHERE trên dữ liệu MỚI -> rowcount=0 -> bị chặn
    bằng DomainError. Trả về (results, errors) — mỗi phần tử là ("a"|"b", giá_trị/exception)."""
    paused = threading.Event()
    _hold_open_once(monkeypatch, "record_audit", paused)
    results, errors = [], []

    def caller_a():
        db = SessionLocal()
        try:
            results.append(("a", call_fn(db)))
        except Exception as e:
            errors.append(("a", e))
        finally:
            db.close()

    def caller_b():
        assert paused.wait(timeout=5), "luồng A không kịp chạy tới điểm giữ khóa trong 5s"
        db = SessionLocal()
        try:
            results.append(("b", call_fn(db)))
        except Exception as e:
            errors.append(("b", e))
        finally:
            db.close()

    ta, tb = threading.Thread(target=caller_a), threading.Thread(target=caller_b)
    ta.start()
    tb.start()
    ta.join(timeout=10)
    tb.join(timeout=10)
    return results, errors


def _assert_exactly_one_won(results, errors):
    assert len(results) == 1, f"Phải đúng 1 luồng xử lý THÀNH CÔNG, thực tế: {results}"
    assert len(errors) == 1, f"Luồng còn lại phải bị CHẶN, thực tế: {errors}"
    assert isinstance(errors[0][1], DomainError), f"Luồng thua phải bị chặn bằng DomainError, thực tế: {errors[0][1]!r}"


def test_approve_sang_ngang_race_only_one_transfer_wins(monkeypatch):
    user = _make_user()
    mat_id = _make_material()
    lot_id = _make_lot(mat_id, 100.0, "Kho công ty")
    db = SessionLocal()
    try:
        req = SangNgangRequest(request_id=new_id(), request_code=f"SNG-RACE-{new_id()[:5].upper()}",
                               lot_id=lot_id, quantity=100.0, uom="kg", status="pending",
                               created_by=user.username, created_at=utcnow())
        db.add(req)
        db.commit()
        request_id = req.request_id
    finally:
        db.close()

    results, errors = _run_race(monkeypatch,
                                lambda db: warehouse_svc.approve_sang_ngang(db, request_id, user))
    _assert_exactly_one_won(results, errors)

    lot = _get(MaterialLot, lot_id)
    assert lot.location == "Kho phân xưởng" and lot.quantity == pytest.approx(100.0), (
        "Lô phải chuyển ĐÚNG 1 lần sang Kho phân xưởng, không bị duyệt đúp/tách thừa.")
    assert _get(SangNgangRequest, request_id).status == "approved"
    assert _count_movements(lot_id, "sang_ngang") == 1, "Chỉ được đúng 1 StockMovement — không ghi đúp."


def test_approve_transfer_px_request_race_only_one_transfer_wins(monkeypatch):
    user = _make_user()
    mat_id = _make_material()
    lot_id = _make_lot(mat_id, 50.0, "Kho phân xưởng")
    db = SessionLocal()
    try:
        req = TransferPxRequest(request_id=new_id(), request_code=f"DCPX-RACE-{new_id()[:5].upper()}",
                                lot_id=lot_id, quantity=50.0, uom="kg", status="pending",
                                created_by=user.username, created_at=utcnow())
        db.add(req)
        db.commit()
        request_id = req.request_id
    finally:
        db.close()

    results, errors = _run_race(monkeypatch,
                                lambda db: warehouse_svc.approve_transfer_px_request(db, request_id, user))
    _assert_exactly_one_won(results, errors)

    lot = _get(MaterialLot, lot_id)
    assert lot.location == "Kho công ty" and lot.quantity == pytest.approx(50.0)
    assert _get(TransferPxRequest, request_id).status == "approved"
    assert _count_movements(lot_id, "dieu_chuyen") == 1


def test_approve_transfer_kcpx_request_race_only_one_transfer_wins(monkeypatch):
    user = _make_user()
    mat_id = _make_material()
    lot_id = _make_lot(mat_id, 60.0, "Kho công ty")
    db = SessionLocal()
    try:
        wsloc = MaterialLocation(loc_id=new_id(), code=f"RACE-WS-{new_id()[:6]}", name="Vị trí test",
                                 active=True, scope="phan_xuong")
        db.add(wsloc)
        req = TransferKcPxRequest(request_id=new_id(), request_code=f"DCKP-RACE-{new_id()[:5].upper()}",
                                  lot_id=lot_id, quantity=60.0, uom="kg", status="pending",
                                  created_by=user.username, created_at=utcnow())
        db.add(req)
        db.commit()
        request_id, wsloc_id = req.request_id, wsloc.loc_id
    finally:
        db.close()

    results, errors = _run_race(
        monkeypatch,
        lambda db: warehouse_svc.approve_transfer_kcpx_request(db, request_id, wsloc_id, user))
    _assert_exactly_one_won(results, errors)

    lot = _get(MaterialLot, lot_id)
    assert lot.location == "Kho phân xưởng" and lot.quantity == pytest.approx(60.0)
    assert _get(TransferKcPxRequest, request_id).status == "approved"
    assert _count_movements(lot_id, "dieu_chuyen_kcpx") == 1


def test_fulfill_request_line_race_only_one_transfer_wins(monkeypatch):
    user = _make_user()
    mat_id = _make_material()
    lot_id = _make_lot(mat_id, 20.0, "Kho công ty")
    db = SessionLocal()
    try:
        req = MaterialRequest(request_id=new_id(), request_code=f"PDNK-RACE-{new_id()[:5].upper()}",
                              requested_by=user.username, requested_at=utcnow())
        db.add(req)
        db.flush()
        line = MaterialRequestLine(line_id=new_id(), request_id=req.request_id, seq=0,
                                   material_id=mat_id, quantity=20.0, uom="kg", status="pending")
        db.add(line)
        db.commit()
        request_id, line_id = req.request_id, line.line_id
    finally:
        db.close()

    results, errors = _run_race(
        monkeypatch,
        lambda db: warehouse_svc.fulfill_request_line(db, request_id, line_id, user, lot_id=lot_id, quantity=20.0))
    _assert_exactly_one_won(results, errors)

    lot = _get(MaterialLot, lot_id)
    assert lot.location == "Kho phân xưởng" and lot.quantity == pytest.approx(20.0)
    line_final = _get(MaterialRequestLine, line_id)
    assert line_final.status == "fulfilled"
    assert _count_movements(lot_id, "xuat_theo_de_nghi") == 1


def test_undo_transfer_px_request_race_only_one_reversal_wins(monkeypatch):
    user = _make_user()
    mat_id = _make_material()
    lot_id = _make_lot(mat_id, 50.0, "Kho công ty")
    db = SessionLocal()
    try:
        req = TransferPxRequest(request_id=new_id(), request_code=f"DCPX-UNDO-{new_id()[:5].upper()}",
                                lot_id=lot_id, quantity=50.0, uom="kg", status="approved",
                                approved_by=user.username, approved_at=utcnow(),
                                created_by=user.username, created_at=utcnow())
        db.add(req)
        db.flush()
        # Mô phỏng TRẠNG THÁI SAU KHI approve_transfer_px_request đã chạy thật: lô đã nằm sẵn ở
        # Kho công ty (nơi tạo lô ở trên) — StockMovement("transfer") ghi lại đúng chiều đó.
        mv = warehouse_svc._move(db, "transfer", _get(MaterialLot, lot_id), 50.0, user,
                                 location_to="Kho công ty", mode="dieu_chuyen")
        req.movement_id = mv.movement_id
        db.commit()
        request_id = req.request_id
    finally:
        db.close()

    results, errors = _run_race(monkeypatch,
                                lambda db: warehouse_svc.undo_transfer_px_request(db, request_id, user))
    _assert_exactly_one_won(results, errors)

    lot = _get(MaterialLot, lot_id)
    assert lot.location == "Kho phân xưởng" and lot.quantity == pytest.approx(50.0), (
        "Hoàn tác phải trả lô về lại Kho phân xưởng ĐÚNG 1 lần.")
    assert _get(TransferPxRequest, request_id).status == "pending"
    assert _count_movements(lot_id, "dieu_chuyen") == 2  # 1 lần duyệt (setup) + 1 lần hoàn tác, KHÔNG phải 3


def test_undo_transfer_kcpx_request_race_only_one_reversal_wins(monkeypatch):
    user = _make_user()
    mat_id = _make_material()
    lot_id = _make_lot(mat_id, 40.0, "Kho phân xưởng")
    db = SessionLocal()
    try:
        wsloc = MaterialLocation(loc_id=new_id(), code=f"RACE-WS2-{new_id()[:6]}", name="Vị trí test",
                                 active=True, scope="phan_xuong")
        db.add(wsloc)
        req = TransferKcPxRequest(request_id=new_id(), request_code=f"DCKP-UNDO-{new_id()[:5].upper()}",
                                  lot_id=lot_id, quantity=40.0, uom="kg", status="approved",
                                  approved_by=user.username, approved_at=utcnow(),
                                  created_by=user.username, created_at=utcnow())
        db.add(req)
        db.flush()
        # Mô phỏng TRẠNG THÁI SAU KHI approve_transfer_kcpx_request đã chạy thật: lô đã nằm sẵn ở
        # Kho phân xưởng (nơi tạo lô ở trên) — StockMovement("transfer") ghi lại đúng chiều đó.
        mv = warehouse_svc._move(db, "transfer", _get(MaterialLot, lot_id), 40.0, user,
                                 location_to="Kho phân xưởng", mode="dieu_chuyen_kcpx")
        req.movement_id, req.workshop_location_id = mv.movement_id, wsloc.loc_id
        db.commit()
        request_id = req.request_id
    finally:
        db.close()

    results, errors = _run_race(monkeypatch,
                                lambda db: warehouse_svc.undo_transfer_kcpx_request(db, request_id, user))
    _assert_exactly_one_won(results, errors)

    lot = _get(MaterialLot, lot_id)
    assert lot.location == "Kho công ty" and lot.quantity == pytest.approx(40.0), (
        "Hoàn tác phải trả lô về lại Kho công ty ĐÚNG 1 lần.")
    assert _get(TransferKcPxRequest, request_id).status == "pending"
    assert _count_movements(lot_id, "dieu_chuyen_kcpx") == 2


def test_undo_sang_ngang_race_only_one_reversal_wins(monkeypatch):
    user = _make_user()
    mat_id = _make_material()
    lot_id = _make_lot(mat_id, 70.0, "Kho phân xưởng")
    db = SessionLocal()
    try:
        req = SangNgangRequest(request_id=new_id(), request_code=f"SNG-UNDO-{new_id()[:5].upper()}",
                               lot_id=lot_id, quantity=70.0, uom="kg", status="approved",
                               approved_by=user.username, approved_at=utcnow(),
                               created_by=user.username, created_at=utcnow())
        db.add(req)
        db.flush()
        # Mô phỏng TRẠNG THÁI SAU KHI approve_sang_ngang đã chạy thật: lô đã nằm sẵn ở Kho phân
        # xưởng (nơi tạo lô ở trên) — StockMovement("transfer") ghi lại đúng chiều đó.
        mv = warehouse_svc._move(db, "transfer", _get(MaterialLot, lot_id), 70.0, user,
                                 location_to="Kho phân xưởng", mode="sang_ngang")
        # flush TRƯỚC khi gán movement_id — mirror fix import_mapping.py::save_profile (IT
        # 2026-12-13): SangNgangRequest.movement_id là ForeignKey("stock_movement.movement_id")
        # KHÔNG khai relationship(), nên 1 lượt flush gộp UPDATE req + INSERT mv có thể không
        # được SQLAlchemy sắp đúng thứ tự trên SQL Server.
        db.flush()
        req.movement_id = mv.movement_id
        db.commit()
        request_id = req.request_id
    finally:
        db.close()

    results, errors = _run_race(monkeypatch,
                                lambda db: warehouse_svc.undo_sang_ngang(db, request_id, user))
    _assert_exactly_one_won(results, errors)

    lot = _get(MaterialLot, lot_id)
    assert lot.location == "Kho công ty" and lot.quantity == pytest.approx(70.0), (
        "Hoàn tác phải trả lô về lại Kho công ty ĐÚNG 1 lần.")
    assert _get(SangNgangRequest, request_id).status == "pending"
    assert _count_movements(lot_id, "sang_ngang") == 2


def test_undo_count_race_only_one_reversal_wins(monkeypatch):
    user = _make_user()
    mat_id = _make_material()
    lot_id = _make_lot(mat_id, 100.0, "Kho công ty")
    db = SessionLocal()
    try:
        count = StockCount(count_id=new_id(), count_code=f"KK-RACE-{new_id()[:5].upper()}",
                          location="Kho công ty", status="posted",
                          created_by=user.username, created_at=utcnow(), posted_by=user.username,
                          posted_at=utcnow())
        db.add(count)
        db.flush()
        line = StockCountLine(line_id=new_id(), count_id=count.count_id, material_id=mat_id,
                              lot_id=lot_id, system_qty=100.0, counted_qty=130.0, uom="kg")
        db.add(line)
        lot = db.get(MaterialLot, lot_id)
        lot.quantity = 130.0  # post_count THẬT đã cộng +30 trước đó (mô phỏng lại, không gọi post_count)
        db.commit()
        count_id = count.count_id
    finally:
        db.close()

    results, errors = _run_race(monkeypatch,
                                lambda db: warehouse_svc.undo_count(db, count_id, user))
    _assert_exactly_one_won(results, errors)

    lot = _get(MaterialLot, lot_id)
    assert lot.quantity == pytest.approx(100.0), (
        "Phải trừ lại ĐÚNG 1 lần diff=+30 (130 -> 100) — nếu trừ đúp sẽ còn 70, không phải 100.")
    assert _get(StockCount, count_id).status == "draft"
