"""Điều chuyển kho công ty — 2 chiều:

1. Kho phân xưởng → Kho công ty: đề nghị (vanhanh, warehouse.request) → duyệt (thukho,
   warehouse.receive) mới thật sự chuyển kho — sau khi duyệt chỉ ADMIN mới hoàn tác được
   (services/warehouse.py::create_transfer_px_request/approve_transfer_px_request/
   reject_transfer_px_request/undo_transfer_px_request).
2. Kho công ty → Nhà máy khác: thukho (warehouse.issue) xuất ngay, tự do hoàn tác cho tới khi
   truongphong_kh (warehouse.transfer_approve_factory) duyệt — sau đó chỉ ADMIN mới hoàn tác
   được (services/warehouse.py::transfer_to_factory/approve_transfer_to_factory, undo_issue).

Cũng test guarded-delete cho FactoryLocation (danh mục nhà máy khác)."""

import os
import tempfile
from datetime import timedelta

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest
from fastapi.testclient import TestClient

from app.common import utcnow
from app.main import app
from app import seed as seed_mod


@pytest.fixture(scope="module", autouse=True)
def _seeded():
    seed_mod.seed()
    yield


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def _login(client, u, p):
    r = client.post("/api/auth/login", json={"username": u, "password": p})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture(scope="module")
def admin_h(client):
    return _login(client, "admin", "AdminTest123")


@pytest.fixture(scope="module")
def vanhanh_h(client):
    return _login(client, "vanhanh", "123456")


@pytest.fixture(scope="module")
def thukho_h(client):
    return _login(client, "thukho", "123456")


@pytest.fixture(scope="module")
def kcs_h(client):
    return _login(client, "kcs", "123456")


@pytest.fixture(scope="module")
def truongphong_kh_h(client):
    return _login(client, "truongphong_kh", "123456")


def _create_material(client, admin_h, code):
    r = client.post("/api/materials", headers=admin_h,
                    json={"code": code, "name": f"Vật tư {code}", "uom": "kg", "category": "other"})
    assert r.status_code == 201, r.text
    return r.json()["material_id"]


def _receive_at_workshop(client, thukho_h, mat_id, lot_code, qty=50):
    """Nhập kho công ty rồi chuyển thẳng (transfer đã có sẵn) sang Kho phân xưởng."""
    rc = client.post("/api/warehouse/receive", headers=thukho_h,
                     json={"lot_code": lot_code, "material_id": mat_id, "quantity": qty, "uom": "kg"})
    assert rc.status_code == 200, rc.text
    lot_id = rc.json()["lot_id"]
    tr = client.post("/api/warehouse/transfer", headers=thukho_h,
                     json={"lot_id": lot_id, "quantity": qty, "location_to": "Kho phân xưởng"})
    assert tr.status_code == 200, tr.text
    return lot_id


def _create_factory(client, admin_h, code, name):
    r = client.post("/api/factory-locations", headers=admin_h, json={"code": code, "name": name})
    assert r.status_code == 201, r.text
    return r.json()["factory_id"]


# ---- Chiều 1: Kho phân xưởng → Kho công ty ----

def test_transfer_px_request_full_flow(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "TPW-FULL")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-TPW-FULL", qty=40)

    req = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                      json={"lot_id": lot_id, "quantity": 40, "reason": "Nhận thừa"})
    assert req.status_code == 201, req.text
    body = req.json()
    assert body["status"] == "pending"
    request_id = body["request_id"]

    # chưa động tồn kho lúc tạo — lô vẫn còn ở Kho phân xưởng
    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_id"] == lot_id)
    assert "phân xưởng" in lot["location"].lower()

    # vanhanh (chỉ có warehouse.request) không được duyệt
    denied = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/approve", headers=vanhanh_h)
    assert denied.status_code == 403, denied.text

    ok = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/approve", headers=thukho_h)
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "approved"

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_id"] == lot_id)
    assert lot["location"] == "Kho công ty"

    # đã duyệt — thukho (không phải admin) không hoàn tác được
    denied_undo = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/undo", headers=thukho_h)
    assert denied_undo.status_code == 403, denied_undo.text

    undo = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/undo", headers=admin_h)
    assert undo.status_code == 200, undo.text
    assert undo.json()["reversed"] is True

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_id"] == lot_id)
    assert "phân xưởng" in lot["location"].lower()

    # hoàn tác lần 2 phải bị chặn
    undo_again = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/undo", headers=admin_h)
    assert undo_again.status_code == 409, undo_again.text


def test_undo_transfer_px_request_blocked_when_lot_used_further(client, admin_h, thukho_h, vanhanh_h):
    """Sau khi duyệt (lô đã sang Kho công ty), nếu lô đó đã bị xuất tiếp thì không thể hoàn tác
    điều chuyển nữa — hoàn tác sẽ làm sai lệch tồn 2 đầu (yêu cầu người dùng 2026-09-21)."""
    mat_id = _create_material(client, admin_h, "TPW-USED")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-TPW-USED", qty=40)

    req = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                      json={"lot_id": lot_id, "quantity": 40, "reason": "Nhận thừa"})
    request_id = req.json()["request_id"]
    ok = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/approve", headers=thukho_h)
    assert ok.status_code == 200, ok.text

    lots = client.get("/api/lots", headers=admin_h).json()
    lot_at_company = next(l for l in lots if l["lot_id"] == lot_id and l["location"] == "Kho công ty")

    # Xuất tiếp 1 phần lô ngay tại Kho công ty sau khi đã nhận về.
    iss = client.post("/api/warehouse/issue", headers=admin_h,
                      json={"lot_id": lot_at_company["lot_id"], "quantity": 10, "mode": "tu_do"})
    assert iss.status_code == 200, iss.text

    blocked = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/undo", headers=admin_h)
    assert blocked.status_code == 409, blocked.text
    assert "dùng" in blocked.json()["detail"].lower() or "xuất" in blocked.json()["detail"].lower()


def test_transfer_px_request_requested_transfer_date_used_as_stock_effective_date(client, admin_h, thukho_h, vanhanh_h):
    """"Ngày đề nghị điều chuyển" (khai lúc tạo đề nghị, chiều Phân xưởng -> Công ty) — khi Kho
    công ty duyệt, dùng làm mốc hiệu lực (`ts`) của StockMovement transfer, mirror
    TransferKcPxRequest.requested_transfer_date (yêu cầu người dùng 2026-09-16: áp dụng cho cả
    2 chiều điều chuyển)."""
    mat_id = _create_material(client, admin_h, "TPW-RTD01")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-TPW-RTD01", qty=40)
    # requested_date phải SAU lúc lô thực sự về Kho phân xưởng (_receive_at_workshop's transfer()
    # dùng utcnow() thật, không backdate được qua endpoint chung /transfer) — approve_transfer_px_
    # request nay chặn khai ngày sớm hơn lúc lô có đủ tồn (xem services/warehouse.py::
    # _assert_transfer_date_has_stock, rà soát 2026-10-11).
    requested_date = utcnow()

    req = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                      json={"lot_id": lot_id, "quantity": 40,
                           "requested_transfer_date": requested_date.isoformat()})
    assert req.status_code == 201, req.text
    assert req.json()["requested_transfer_date"] is not None
    request_id = req.json()["request_id"]

    ok = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/approve", headers=thukho_h)
    assert ok.status_code == 200, ok.text

    before = (requested_date - timedelta(minutes=1)).isoformat()
    stock_before = client.get("/api/warehouse/stock/as-of", headers=admin_h,
                              params={"as_of": before, "location": "Kho công ty"}).json()
    row_before = next((r for r in stock_before if r["material_id"] == mat_id), None)
    assert row_before is None or row_before["on_hand"] == 0.0

    stock_at = client.get("/api/warehouse/stock/as-of", headers=admin_h,
                          params={"as_of": requested_date.isoformat(), "location": "Kho công ty"}).json()
    row_at = next(r for r in stock_at if r["material_id"] == mat_id)
    assert row_at["on_hand"] == 40.0


def test_approve_px_blocked_when_requested_transfer_date_before_lot_at_workshop(client, admin_h, thukho_h, vanhanh_h):
    """Bug thực tế 2026-10-11 (rà soát toàn bộ luồng Đề nghị/Điều chuyển): approve_transfer_px_
    request trước đây KHÔNG kiểm tra "Ngày đề nghị điều chuyển" có sớm hơn lúc lô thực sự về Kho
    phân xưởng hay không — cùng lớp lỗi "backdated transfer trước khi nhận kho" đã vá ở
    fulfill_request_line (2026-09-18) nhưng sót luồng này. Nay phải chặn."""
    too_early = utcnow()   # chụp TRƯỚC khi lô thực sự về Kho phân xưởng (bên dưới).
    mat_id = _create_material(client, admin_h, "TPW-BACKDATE")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-TPW-BACKDATE", qty=40)

    req = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                      json={"lot_id": lot_id, "quantity": 40,
                           "requested_transfer_date": too_early.isoformat()})
    assert req.status_code == 201, req.text
    request_id = req.json()["request_id"]

    ap = client.post(f"/api/warehouse/transfer-px-requests/{request_id}/approve", headers=thukho_h)
    assert ap.status_code == 409, ap.text
    assert "chưa đủ tồn" in ap.json()["detail"]

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_id"] == lot_id)
    assert "phân xưởng" in lot["location"].lower()
    assert lot["quantity"] == 40


def test_update_transfer_px_request_can_set_and_clear_requested_transfer_date(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "TPW-RTD02")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-TPW-RTD02", qty=10)
    req = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                      json={"lot_id": lot_id, "quantity": 10})
    assert req.status_code == 201, req.text
    assert req.json()["requested_transfer_date"] is None
    request_id = req.json()["request_id"]

    date1 = utcnow() - timedelta(hours=2)
    upd = client.put(f"/api/warehouse/transfer-px-requests/{request_id}", headers=vanhanh_h,
                     json={"quantity": 10, "requested_transfer_date": date1.isoformat()})
    assert upd.status_code == 200, upd.text
    assert upd.json()["requested_transfer_date"] is not None

    upd2 = client.put(f"/api/warehouse/transfer-px-requests/{request_id}", headers=vanhanh_h,
                      json={"quantity": 9})
    assert upd2.status_code == 200, upd2.text
    assert upd2.json()["requested_transfer_date"] is not None   # không gửi field -> giữ nguyên

    upd3 = client.put(f"/api/warehouse/transfer-px-requests/{request_id}", headers=vanhanh_h,
                      json={"quantity": 9, "requested_transfer_date": None})
    assert upd3.status_code == 200, upd3.text
    assert upd3.json()["requested_transfer_date"] is None   # gửi null -> xoá


def test_transfer_px_request_reject(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "TPW-REJ")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-TPW-REJ", qty=10)

    req = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                      json={"lot_id": lot_id, "quantity": 10}).json()
    r = client.post(f"/api/warehouse/transfer-px-requests/{req['request_id']}/reject",
                    headers=thukho_h, json={"reason": "Sai số lượng"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "rejected"

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_id"] == lot_id)
    assert "phân xưởng" in lot["location"].lower()   # tồn kho không đổi


def test_transfer_px_request_blocked_when_not_at_workshop(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "TPW-NOTWS")
    rc = client.post("/api/warehouse/receive", headers=thukho_h,
                     json={"lot_code": "LOT-TPW-NOTWS", "material_id": mat_id, "quantity": 5, "uom": "kg"})
    lot_id = rc.json()["lot_id"]
    r = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                    json={"lot_id": lot_id, "quantity": 5})
    assert r.status_code == 409, r.text


def test_transfer_px_request_requires_perm(client, admin_h, thukho_h, kcs_h):
    mat_id = _create_material(client, admin_h, "TPW-PERM")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-TPW-PERM", qty=5)
    r = client.post("/api/warehouse/transfer-px-requests", headers=kcs_h,
                    json={"lot_id": lot_id, "quantity": 5})
    assert r.status_code == 403, r.text


def test_transfer_px_request_blocked_when_other_pending_would_exceed_stock(client, admin_h, thukho_h, vanhanh_h):
    """Mirror test_create_blocked_when_other_pending_request_would_exceed_stock (chiều kcpx) —
    2 đề nghị pending trên CÙNG 1 lô cộng lại vượt tồn thật phải bị chặn ngay lúc tạo đề nghị thứ
    2, không để tới lúc duyệt (phát hiện thực tế 2026-09-24)."""
    mat_id = _create_material(client, admin_h, "TPW-DBL")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-TPW-DBL", qty=100)
    r1 = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                     json={"lot_id": lot_id, "quantity": 60})
    assert r1.status_code == 201, r1.text

    r2 = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                     json={"lot_id": lot_id, "quantity": 50})
    assert r2.status_code == 409, r2.text
    assert "40" in r2.json()["detail"]

    r3 = client.post("/api/warehouse/transfer-px-requests", headers=vanhanh_h,
                     json={"lot_id": lot_id, "quantity": 40})
    assert r3.status_code == 201, r3.text


# ---- Chiều 2: Kho công ty → Nhà máy khác ----

def test_transfer_to_factory_full_flow(client, admin_h, thukho_h, truongphong_kh_h):
    factory_id = _create_factory(client, admin_h, "NM-01", "Nhà máy Đông Mai 2")
    mat_id = _create_material(client, admin_h, "CTNM-FULL")
    rc = client.post("/api/warehouse/receive", headers=thukho_h,
                     json={"lot_code": "LOT-CTNM-FULL", "material_id": mat_id, "quantity": 60, "uom": "kg"})
    lot_id = rc.json()["lot_id"]

    r = client.post("/api/warehouse/transfer-to-factory", headers=thukho_h,
                    json={"lot_id": lot_id, "quantity": 60, "factory_id": factory_id, "reason": "Hỗ trợ NM khác"})
    assert r.status_code == 200, r.text
    movement_id = r.json()["movement_id"]

    lot = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lot if l["lot_id"] == lot_id)
    assert lot["quantity"] == 0

    # Hoàn tác điều chuyển sang nhà máy khác CHỈ ADMIN, kể cả khi CHƯA duyệt (yêu cầu người
    # dùng 2026-09-14: "tất cả hoàn tác cũng chỉ cho admin hoàn tác") — thukho bị chặn dù đã
    # tự tay điều chuyển, chỉ admin mới hoàn tác được.
    denied_undo1 = client.post(f"/api/warehouse/movements/{movement_id}/undo-issue", headers=thukho_h)
    assert denied_undo1.status_code == 403, denied_undo1.text

    undo1 = client.post(f"/api/warehouse/movements/{movement_id}/undo-issue", headers=admin_h)
    assert undo1.status_code == 200, undo1.text
    lot = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lot if l["lot_id"] == lot_id)
    assert lot["quantity"] == 60

    # điều chuyển lần 2 rồi để truongphong_kh duyệt
    r2 = client.post("/api/warehouse/transfer-to-factory", headers=thukho_h,
                     json={"lot_id": lot_id, "quantity": 60, "factory_id": factory_id})
    movement_id2 = r2.json()["movement_id"]

    denied_approve = client.post(f"/api/warehouse/movements/{movement_id2}/approve-factory", headers=thukho_h)
    assert denied_approve.status_code == 403, denied_approve.text

    approve = client.post(f"/api/warehouse/movements/{movement_id2}/approve-factory", headers=truongphong_kh_h)
    assert approve.status_code == 200, approve.text
    assert approve.json()["approved_by"] == "truongphong_kh"

    # đã duyệt — thukho không hoàn tác được nữa, chỉ admin
    denied_undo = client.post(f"/api/warehouse/movements/{movement_id2}/undo-issue", headers=thukho_h)
    assert denied_undo.status_code == 403, denied_undo.text

    undo2 = client.post(f"/api/warehouse/movements/{movement_id2}/undo-issue", headers=admin_h)
    assert undo2.status_code == 200, undo2.text
    lot = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lot if l["lot_id"] == lot_id)
    assert lot["quantity"] == 60


def test_transfer_to_factory_requested_transfer_date_used_as_movement_ts(client, admin_h, thukho_h):
    """"Ngày đề nghị điều chuyển" (tuỳ chọn) — dùng làm `ts` hiệu lực của StockMovement thay vì
    giờ bấm nút thật (yêu cầu người dùng 2026-09-16, mirror TransferKcPxRequest.
    requested_transfer_date/MaterialRequest.requested_receipt_date)."""
    from datetime import timedelta
    from app.common import utcnow
    factory_id = _create_factory(client, admin_h, "NM-RTD01", "Nhà máy test RTD")
    mat_id = _create_material(client, admin_h, "CTNM-RTD01")
    rc = client.post("/api/warehouse/receive", headers=thukho_h,
                     json={"lot_code": "LOT-CTNM-RTD01", "material_id": mat_id, "quantity": 20, "uom": "kg",
                           "received_at": (utcnow() - timedelta(hours=2)).isoformat()})
    lot_id = rc.json()["lot_id"]

    # requested_date phải SAU received_at — issue() nay chặn khai ngày xuất sớm hơn lúc lô có đủ
    # tồn (xem services/warehouse.py::issue, rà soát 2026-10-11).
    requested_date = utcnow() - timedelta(hours=1)
    r = client.post("/api/warehouse/transfer-to-factory", headers=thukho_h,
                    json={"lot_id": lot_id, "quantity": 20, "factory_id": factory_id,
                         "requested_transfer_date": requested_date.isoformat()})
    assert r.status_code == 200, r.text
    movement_id = r.json()["movement_id"]

    movements = client.get("/api/warehouse/movements", headers=admin_h,
                           params={"movement_type": "issue", "mode": "dieu_chuyen_nha_may"}).json()
    mv = next(m for m in movements if m["movement_id"] == movement_id)
    from datetime import datetime
    got = datetime.fromisoformat(mv["ts"].replace("Z", "+00:00"))
    assert abs((got - requested_date).total_seconds()) < 2


def test_transfer_to_factory_blocked_when_at_workshop(client, admin_h, thukho_h):
    factory_id = _create_factory(client, admin_h, "NM-02", "Nhà máy khác 2")
    mat_id = _create_material(client, admin_h, "CTNM-WS")
    lot_id = _receive_at_workshop(client, thukho_h, mat_id, "LOT-CTNM-WS", qty=10)
    r = client.post("/api/warehouse/transfer-to-factory", headers=thukho_h,
                    json={"lot_id": lot_id, "quantity": 10, "factory_id": factory_id})
    assert r.status_code == 409, r.text


def test_transfer_to_factory_requires_perm(client, admin_h, kcs_h):
    factory_id = _create_factory(client, admin_h, "NM-03", "Nhà máy khác 3")
    mat_id = _create_material(client, admin_h, "CTNM-PERM")
    rc = client.post("/api/warehouse/receive", headers=admin_h,
                     json={"lot_code": "LOT-CTNM-PERM", "material_id": mat_id, "quantity": 5, "uom": "kg"})
    lot_id = rc.json()["lot_id"]
    r = client.post("/api/warehouse/transfer-to-factory", headers=kcs_h,
                    json={"lot_id": lot_id, "quantity": 5, "factory_id": factory_id})
    assert r.status_code == 403, r.text


def test_approve_transfer_to_factory_requires_perm(client, admin_h, thukho_h):
    factory_id = _create_factory(client, admin_h, "NM-04", "Nhà máy khác 4")
    mat_id = _create_material(client, admin_h, "CTNM-APPROVEPERM")
    rc = client.post("/api/warehouse/receive", headers=admin_h,
                     json={"lot_code": "LOT-CTNM-APPROVEPERM", "material_id": mat_id, "quantity": 5, "uom": "kg"})
    lot_id = rc.json()["lot_id"]
    r = client.post("/api/warehouse/transfer-to-factory", headers=thukho_h,
                    json={"lot_id": lot_id, "quantity": 5, "factory_id": factory_id})
    movement_id = r.json()["movement_id"]
    denied = client.post(f"/api/warehouse/movements/{movement_id}/approve-factory", headers=thukho_h)
    assert denied.status_code == 403, denied.text


# ---- Danh mục Nhà máy khác: CRUD + guarded delete ----

def test_factory_location_crud_and_guarded_delete(client, admin_h, thukho_h):
    factory_id = _create_factory(client, admin_h, "NM-CRUD", "Nhà máy CRUD test")

    upd = client.put(f"/api/factory-locations/{factory_id}", headers=admin_h,
                     json={"code": "NM-CRUD", "name": "Nhà máy CRUD test (sửa)", "active": True})
    assert upd.status_code == 200, upd.text
    assert upd.json()["name"] == "Nhà máy CRUD test (sửa)"

    # chưa dùng — xóa được
    delok = client.delete(f"/api/factory-locations/{factory_id}", headers=admin_h)
    assert delok.status_code == 204, delok.text

    # tạo lại + dùng trong 1 giao dịch điều chuyển → chặn xóa
    factory_id2 = _create_factory(client, admin_h, "NM-CRUD2", "Nhà máy CRUD test 2")
    mat_id = _create_material(client, admin_h, "CTNM-CRUDDEL")
    rc = client.post("/api/warehouse/receive", headers=admin_h,
                     json={"lot_code": "LOT-CTNM-CRUDDEL", "material_id": mat_id, "quantity": 5, "uom": "kg"})
    lot_id = rc.json()["lot_id"]
    client.post("/api/warehouse/transfer-to-factory", headers=thukho_h,
               json={"lot_id": lot_id, "quantity": 5, "factory_id": factory_id2})

    delblocked = client.delete(f"/api/factory-locations/{factory_id2}", headers=admin_h)
    assert delblocked.status_code == 409, delblocked.text
