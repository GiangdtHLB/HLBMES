"""Điều chuyển Kho công ty → Kho phân xưởng cho 1 lô ĐANG CÓ SẴN ở Kho công ty (khác Xuất sang
ngang: không có receive() đi kèm — lô đã tồn tại từ trước). Thủ kho công ty (thukho,
warehouse.issue) tạo đề nghị — CHƯA động tồn kho; Thủ kho phân xưởng (vanhanh, warehouse.request)
duyệt mới thật sự chuyển, BẮT BUỘC chọn vị trí cất tại Phân xưởng (services/warehouse.py::
create_transfer_kcpx_request/approve_transfer_kcpx_request/reject_transfer_kcpx_request/
undo_transfer_kcpx_request). Người tạo đề nghị TỰ CHỌN (tick `require_kcs` lúc tạo, mặc định
KHÔNG chọn) có đưa lô về lại ON_HOLD (dù trước đó đã qua QC) để buộc KCS duyệt lại trước khi Phân
xưởng duyệt được hay không — KHÔNG còn tự suy theo vật tư có chỉ tiêu chất lượng bắt buộc trong
Danh mục nữa (yêu cầu người dùng 2026-09-30)."""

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
def thukho_h(client):
    return _login(client, "thukho", "123456")


@pytest.fixture(scope="module")
def vanhanh_h(client):
    return _login(client, "vanhanh", "123456")


@pytest.fixture(scope="module")
def kcs_h(client):
    return _login(client, "kcs", "123456")


def _create_material(client, admin_h, code):
    r = client.post("/api/materials", headers=admin_h,
                    json={"code": code, "name": f"Vật tư {code}", "uom": "kg", "category": "other"})
    assert r.status_code == 201, r.text
    return r.json()["material_id"]


def _receive_lot(client, thukho_h, lot_code, mat_id, quantity, received_at=None):
    payload = {"lot_code": lot_code, "material_id": mat_id, "quantity": quantity, "uom": "kg"}
    if received_at is not None:
        payload["received_at"] = received_at.isoformat()
    r = client.post("/api/warehouse/receive", headers=thukho_h, json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _get_lot(client, admin_h, lot_id):
    lots = client.get("/api/lots", headers=admin_h).json()
    return next(l for l in lots if l["lot_id"] == lot_id)


def _create_workshop_location(client, admin_h, code):
    r = client.post("/api/warehouse/locations", headers=admin_h,
                    json={"code": code, "name": f"Vị trí {code}", "scope": "phan_xuong"})
    assert r.status_code == 201, r.text
    return r.json()["loc_id"]


def test_create_does_not_move_stock(client, admin_h, thukho_h):
    mat_id = _create_material(client, admin_h, "KCPX-01")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-01", mat_id, 100)
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 40, "reason": "test"})
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["status"] == "pending"
    assert req["quantity"] == 40

    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["location"] == "Kho công ty"
    assert lot["quantity"] == 100
    assert lot["status"] == "available"


def test_thukho_cannot_approve_vanhanh_cannot_create(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "KCPX-02")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-02", mat_id, 50)

    # vanhanh (scope_warehouse=phan_xuong) không tạo được đề nghị cho lô đang ở Kho công ty.
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=vanhanh_h,
                    json={"lot_id": recv["lot_id"], "quantity": 10})
    assert r.status_code == 403, r.text

    r2 = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                     json={"lot_id": recv["lot_id"], "quantity": 10})
    assert r2.status_code == 201, r2.text
    request_id = r2.json()["request_id"]

    loc_id = _create_workshop_location(client, admin_h, "KCPX-LOC-A")
    # thukho (không có warehouse.request) không tự duyệt được đề nghị của chính mình.
    r3 = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=thukho_h,
                     json={"workshop_location_id": loc_id})
    assert r3.status_code == 403, r3.text


def test_approve_requires_valid_workshop_location(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "KCPX-03")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-03", mat_id, 30)
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 30})
    request_id = r.json()["request_id"]

    # Thiếu field bắt buộc -> lỗi validate payload.
    missing = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                          json={})
    assert missing.status_code == 422, missing.text

    # loc_id không tồn tại -> DomainError rõ ràng.
    invalid = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                          json={"workshop_location_id": "khong-ton-tai"})
    assert invalid.status_code == 409, invalid.text
    assert "vị trí" in invalid.json()["detail"].lower()


def test_approve_moves_lot_to_workshop_with_location(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "KCPX-04")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-04", mat_id, 25)
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 25})
    request_id = r.json()["request_id"]
    loc_id = _create_workshop_location(client, admin_h, "KCPX-LOC-B")

    ap = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                     json={"workshop_location_id": loc_id})
    assert ap.status_code == 200, ap.text
    body = ap.json()
    assert body["status"] == "approved"
    assert body["workshop_location_id"] == loc_id

    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert "phân xưởng" in lot["location"].lower()
    assert lot.get("location_id") is None

    # Duyệt lần 2 phải báo lỗi (đã xử lý).
    ap2 = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                      json={"workshop_location_id": loc_id})
    assert ap2.status_code == 409, ap2.text


def test_reject_leaves_lot_unchanged(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "KCPX-05")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-05", mat_id, 20)
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 20})
    request_id = r.json()["request_id"]

    rej = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/reject", headers=vanhanh_h,
                      json={"reason": "Sai vật tư"})
    assert rej.status_code == 200, rej.text
    assert rej.json()["status"] == "rejected"

    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["location"] == "Kho công ty"
    assert lot["quantity"] == 20
    assert lot["status"] == "available"


def test_undo_after_approve_admin_only(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "KCPX-06")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-06", mat_id, 15)
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 15})
    request_id = r.json()["request_id"]
    loc_id = _create_workshop_location(client, admin_h, "KCPX-LOC-C")
    client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
               json={"workshop_location_id": loc_id})

    u1 = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/undo", headers=vanhanh_h)
    assert u1.status_code == 403, u1.text

    u2 = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/undo", headers=admin_h)
    assert u2.status_code == 200, u2.text
    assert u2.json()["status"] == "pending"
    assert u2.json()["workshop_location_id"] is None

    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["location"] == "Kho công ty"
    assert lot["quantity"] == 15


def test_undo_transfer_kcpx_blocked_when_lot_used_further(client, admin_h, thukho_h, vanhanh_h):
    """Sau khi duyệt (lô đã sang Kho phân xưởng), nếu lô đó đã bị xuất tiếp thì không thể hoàn
    tác điều chuyển nữa (yêu cầu người dùng 2026-09-21)."""
    mat_id = _create_material(client, admin_h, "KCPX-USED")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-USED", mat_id, 15)
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 15})
    request_id = r.json()["request_id"]
    loc_id = _create_workshop_location(client, admin_h, "KCPX-LOC-USED")
    ap = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                     json={"workshop_location_id": loc_id})
    assert ap.status_code == 200, ap.text
    lot = _get_lot(client, admin_h, recv["lot_id"])

    iss = client.post("/api/warehouse/issue", headers=admin_h,
                      json={"lot_id": lot["lot_id"], "quantity": 5, "mode": "tu_do"})
    assert iss.status_code == 200, iss.text

    blocked = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/undo", headers=admin_h)
    assert blocked.status_code == 409, blocked.text


def test_qc_required_material_rehold_on_create_blocks_until_kcs_release(client, admin_h, thukho_h, vanhanh_h, kcs_h):
    """Tick `require_kcs=True` lúc tạo -> lô bị đưa lại về HOLD dù trước đó đã qua QC, Phân xưởng
    không duyệt được cho tới khi KCS duyệt lại (bất kể vật tư có/không cấu hình chỉ tiêu bắt buộc
    trong Danh mục — require_kcs giờ là lựa chọn thủ công, không tự suy từ material nữa)."""
    mat_id = _create_material(client, admin_h, "KCPX-QC-01")
    p = client.post("/api/qc/parameters", headers=admin_h,
                    json={"code": "KCPX_QC_PARAM", "name": "Độ ẩm", "unit": "%", "lsl": 3, "usl": 6})
    assert p.status_code == 201, p.text
    param_id = p.json()["param_id"]
    g = client.post("/api/qc/groups", headers=admin_h,
                    json={"code": "KCPX-GRP-01", "name": "Chỉ tiêu điều chuyển kcpx test"})
    assert g.status_code == 201, g.text
    group_id = g.json()["group_id"]
    it = client.post(f"/api/qc/groups/{group_id}/items", headers=admin_h,
                     json={"param_id": param_id, "mandatory": True})
    assert it.status_code == 201, it.text
    link = client.post(f"/api/materials/{mat_id}/qc-groups", headers=admin_h,
                       json={"group_id": group_id, "mandatory": True})
    assert link.status_code == 201, link.text

    # Nhận hàng -> HOLD ngay (vật tư có chỉ tiêu bắt buộc) -> KCS duyệt lần đầu -> released.
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-QC-01", mat_id, 60)
    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["status"] == "on_hold"
    rec = client.post("/api/quality/results", headers=thukho_h,
                      json={"scope_type": "lot", "scope_id": lot["lot_id"], "parameter": "KCPX_QC_PARAM",
                            "value": 4.5, "lower_limit": 3, "upper_limit": 6})
    assert rec.status_code == 201, rec.text
    rel = client.post("/api/quality/hold", headers=kcs_h,
                      json={"scope_type": "lot", "scope_id": lot["lot_id"], "on_hold": False})
    assert rel.status_code == 200, rel.text
    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["status"] != "on_hold"

    # Tạo đề nghị điều chuyển CT->PX cho lô ĐÃ được duyệt trước đó, TICK require_kcs -> bị đưa
    # lại về HOLD.
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 60, "require_kcs": True})
    assert r.status_code == 201, r.text
    assert r.json()["require_kcs"] is True
    request_id = r.json()["request_id"]
    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["status"] == "on_hold"

    # Phân xưởng chưa duyệt được vì lô đang chờ KCS duyệt lại.
    loc_id = _create_workshop_location(client, admin_h, "KCPX-LOC-QC")
    blocked = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                          json={"workshop_location_id": loc_id})
    assert blocked.status_code == 409, blocked.text
    assert "KCS" in blocked.json()["detail"]

    # KCS duyệt (release) lại -> Phân xưởng duyệt được.
    rel2 = client.post("/api/quality/hold", headers=kcs_h,
                       json={"scope_type": "lot", "scope_id": lot["lot_id"], "on_hold": False})
    assert rel2.status_code == 200, rel2.text
    ap = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                     json={"workshop_location_id": loc_id})
    assert ap.status_code == 200, ap.text
    assert ap.json()["status"] == "approved"


def test_require_kcs_false_default_skips_hold_even_for_qc_required_material(client, admin_h, thukho_h, vanhanh_h):
    """KHÔNG tick require_kcs (mặc định False) -> lô KHÔNG bị đưa về HOLD dù vật tư đang cấu hình
    chỉ tiêu chất lượng bắt buộc trong Danh mục -> Phân xưởng duyệt được ngay, không cần qua KCS
    (yêu cầu người dùng 2026-09-30: "nếu không chọn thì mặc định lô đó chuyển sang phân xưởng để
    duyệt, không cần duyệt qua KCS")."""
    mat_id = _create_material(client, admin_h, "KCPX-QC-02")
    p = client.post("/api/qc/parameters", headers=admin_h,
                    json={"code": "KCPX_QC_PARAM2", "name": "Độ ẩm 2", "unit": "%", "lsl": 3, "usl": 6})
    assert p.status_code == 201, p.text
    param_id = p.json()["param_id"]
    g = client.post("/api/qc/groups", headers=admin_h,
                    json={"code": "KCPX-GRP-02", "name": "Chỉ tiêu điều chuyển kcpx test 2"})
    assert g.status_code == 201, g.text
    group_id = g.json()["group_id"]
    it = client.post(f"/api/qc/groups/{group_id}/items", headers=admin_h,
                     json={"param_id": param_id, "mandatory": True})
    assert it.status_code == 201, it.text
    link = client.post(f"/api/materials/{mat_id}/qc-groups", headers=admin_h,
                       json={"group_id": group_id, "mandatory": True})
    assert link.status_code == 201, link.text

    recv = _receive_lot(client, thukho_h, "KCPX-LOT-QC-02", mat_id, 30)
    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["status"] == "on_hold"   # nhận hàng vẫn HOLD như bình thường (không đổi)

    # KCS duyệt lần đầu -> released, rồi mới tạo đề nghị điều chuyển (không tick require_kcs).
    client.post("/api/quality/results", headers=thukho_h,
               json={"scope_type": "lot", "scope_id": lot["lot_id"], "parameter": "KCPX_QC_PARAM2",
                     "value": 4.5, "lower_limit": 3, "upper_limit": 6})
    client.post("/api/quality/hold", headers=admin_h,
               json={"scope_type": "lot", "scope_id": lot["lot_id"], "on_hold": False})

    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 30})
    assert r.status_code == 201, r.text
    assert r.json()["require_kcs"] is False
    request_id = r.json()["request_id"]
    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["status"] != "on_hold"   # KHÔNG bị đưa lại về HOLD dù vật tư có chỉ tiêu bắt buộc

    # Phân xưởng duyệt được NGAY, không cần KCS xử lý gì thêm.
    loc_id = _create_workshop_location(client, admin_h, "KCPX-LOC-QC-02")
    ap = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                     json={"workshop_location_id": loc_id})
    assert ap.status_code == 200, ap.text
    assert ap.json()["status"] == "approved"


def test_workshop_location_crud_and_delete_guard(client, admin_h, thukho_h, vanhanh_h):
    r = client.post("/api/warehouse/locations", headers=admin_h,
                    json={"code": "KCPX-LOC-CRUD", "name": "Vị trí test CRUD", "zone": "Khu 1",
                          "scope": "phan_xuong"})
    assert r.status_code == 201, r.text
    loc = r.json()
    assert loc["scope"] == "phan_xuong"

    lst = client.get("/api/warehouse/locations", headers=admin_h).json()
    assert any(l["loc_id"] == loc["loc_id"] for l in lst)

    upd = client.put(f"/api/warehouse/locations/{loc['loc_id']}", headers=admin_h,
                     json={"code": "KCPX-LOC-CRUD", "name": "Đã đổi tên", "active": True, "scope": "phan_xuong"})
    assert upd.status_code == 200, upd.text
    assert upd.json()["name"] == "Đã đổi tên"

    # scope không hợp lệ -> báo lỗi rõ ràng.
    bad_scope = client.post("/api/warehouse/locations", headers=admin_h,
                            json={"code": "KCPX-LOC-BADSCOPE", "name": "x", "scope": "khong_hop_le"})
    assert bad_scope.status_code == 409, bad_scope.text

    # Gán 1 lô vào vị trí này (qua điều chuyển thật) -> không xóa được.
    mat_id = _create_material(client, admin_h, "KCPX-07")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-07", mat_id, 5)
    reqr = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                       json={"lot_id": recv["lot_id"], "quantity": 5})
    client.post(f"/api/warehouse/transfer-kcpx-requests/{reqr.json()['request_id']}/approve", headers=vanhanh_h,
               json={"workshop_location_id": loc["loc_id"]})

    dele = client.delete(f"/api/warehouse/locations/{loc['loc_id']}", headers=admin_h)
    assert dele.status_code == 409, dele.text


def test_relocate_lot_workshop(client, admin_h, thukho_h, vanhanh_h):
    """Gán/đổi vị trí kho phân xưởng cho 1 lô đang ở Kho phân xưởng — mirror relocate_lot (Kho
    công ty), qua endpoint riêng /lots/{id}/relocate-workshop."""
    mat_id = _create_material(client, admin_h, "KCPX-08")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-08", mat_id, 12)
    reqr = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                       json={"lot_id": recv["lot_id"], "quantity": 12})
    loc_a = _create_workshop_location(client, admin_h, "KCPX-LOC-D")
    loc_b = _create_workshop_location(client, admin_h, "KCPX-LOC-E")
    ap = client.post(f"/api/warehouse/transfer-kcpx-requests/{reqr.json()['request_id']}/approve",
                     headers=vanhanh_h, json={"workshop_location_id": loc_a})
    assert ap.status_code == 200, ap.text
    lot_id = recv["lot_id"]  # chuyển NGUYÊN lô (quantity == tồn) -> giữ nguyên lot_id

    # Đổi sang vị trí khác trong Kho phân xưởng.
    rel = client.post(f"/api/warehouse/lots/{lot_id}/relocate-workshop", headers=vanhanh_h,
                      json={"workshop_location_id": loc_b})
    assert rel.status_code == 200, rel.text
    assert rel.json()["workshop_location_id"] == loc_b

    lot = _get_lot(client, admin_h, lot_id)
    assert lot["workshop_location_id"] == loc_b

    # thukho (scope kho công ty) không đổi được vị trí lô đang ở Kho phân xưởng.
    forbidden = client.post(f"/api/warehouse/lots/{lot_id}/relocate-workshop", headers=thukho_h,
                            json={"workshop_location_id": loc_a})
    assert forbidden.status_code == 403, forbidden.text

    # Không dùng được endpoint relocate (Kho công ty) cho lô đang ở Kho phân xưởng.
    wrong_endpoint = client.post(f"/api/warehouse/lots/{lot_id}/relocate", headers=vanhanh_h,
                                 json={"location_id": loc_a})
    assert wrong_endpoint.status_code == 409, wrong_endpoint.text


def test_requested_transfer_date_used_as_stock_effective_date(client, admin_h, thukho_h, vanhanh_h):
    """"Ngày đề nghị điều chuyển" (khai lúc tạo đề nghị) — khi Phân xưởng duyệt, dùng làm mốc
    hiệu lực (`ts`) của StockMovement transfer, để "Xem tồn kho theo ngày" ở Kho phân xưởng phản
    ánh đúng ngày đó thay vì ngày Phân xưởng bấm Duyệt (yêu cầu người dùng 2026-09-16, mirror
    MaterialRequest.requested_receipt_date)."""
    mat_id = _create_material(client, admin_h, "KCPX-RTD01")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-RTD01", mat_id, 40, received_at=utcnow() - timedelta(hours=2))
    requested_date = utcnow() - timedelta(hours=1)
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 40,
                         "requested_transfer_date": requested_date.isoformat()})
    assert r.status_code == 201, r.text
    assert r.json()["requested_transfer_date"] is not None
    request_id = r.json()["request_id"]
    loc_id = _create_workshop_location(client, admin_h, "KCPX-LOC-RTD01")

    ap = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                     json={"workshop_location_id": loc_id})
    assert ap.status_code == 200, ap.text

    before = (requested_date - timedelta(minutes=1)).isoformat()
    stock_before = client.get("/api/warehouse/stock/as-of", headers=admin_h,
                              params={"as_of": before, "location": "Kho phân xưởng"}).json()
    row_before = next((row for row in stock_before if row["material_id"] == mat_id), None)
    assert row_before is None or row_before["on_hand"] == 0.0

    stock_at = client.get("/api/warehouse/stock/as-of", headers=admin_h,
                          params={"as_of": requested_date.isoformat(), "location": "Kho phân xưởng"}).json()
    row_at = next(row for row in stock_at if row["material_id"] == mat_id)
    assert row_at["on_hand"] == 40.0


def test_approve_blocked_when_requested_transfer_date_before_receipt(client, admin_h, thukho_h, vanhanh_h):
    """Bug thực tế 2026-10-11 (rà soát toàn bộ luồng Đề nghị/Điều chuyển): approve_transfer_kcpx_
    request trước đây KHÔNG kiểm tra "Ngày đề nghị điều chuyển" có sớm hơn lúc lô thực sự về Kho
    công ty hay không — cho phép ghi StockMovement ở 1 ngày mà lô còn chưa tồn tại (cùng lớp lỗi
    "backdated transfer trước khi nhận kho" đã vá ở fulfill_request_line, 2026-09-18, nhưng sót
    2 luồng chị em TransferPx/Kcpx). Nay phải chặn."""
    mat_id = _create_material(client, admin_h, "KCPX-BACKDATE")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-BACKDATE", mat_id, 40,
                        received_at=utcnow() - timedelta(hours=1))
    too_early = utcnow() - timedelta(hours=2)   # TRƯỚC khi lô về Kho công ty (1 giờ trước).
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 40,
                         "requested_transfer_date": too_early.isoformat()})
    assert r.status_code == 201, r.text
    request_id = r.json()["request_id"]
    loc_id = _create_workshop_location(client, admin_h, "KCPX-LOC-BACKDATE")

    ap = client.post(f"/api/warehouse/transfer-kcpx-requests/{request_id}/approve", headers=vanhanh_h,
                     json={"workshop_location_id": loc_id})
    assert ap.status_code == 409, ap.text
    assert "chưa đủ tồn" in ap.json()["detail"]

    # Đề nghị vẫn còn "pending" (không bị động tồn kho) — lô vẫn ở Kho công ty.
    lot = _get_lot(client, admin_h, recv["lot_id"])
    assert lot["location"] == "Kho công ty"
    assert lot["quantity"] == 40


def test_update_transfer_kcpx_request_can_set_and_clear_requested_transfer_date(client, admin_h, thukho_h):
    mat_id = _create_material(client, admin_h, "KCPX-RTD02")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-RTD02", mat_id, 10)
    r = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                    json={"lot_id": recv["lot_id"], "quantity": 10})
    assert r.status_code == 201, r.text
    assert r.json()["requested_transfer_date"] is None
    request_id = r.json()["request_id"]

    date1 = utcnow() - timedelta(hours=2)
    upd = client.put(f"/api/warehouse/transfer-kcpx-requests/{request_id}", headers=thukho_h,
                     json={"quantity": 10, "requested_transfer_date": date1.isoformat()})
    assert upd.status_code == 200, upd.text
    assert upd.json()["requested_transfer_date"] is not None

    # Không gửi field này -> giữ nguyên (khác gửi null -> xoá).
    upd2 = client.put(f"/api/warehouse/transfer-kcpx-requests/{request_id}", headers=thukho_h,
                      json={"quantity": 9})
    assert upd2.status_code == 200, upd2.text
    assert upd2.json()["requested_transfer_date"] is not None

    upd3 = client.put(f"/api/warehouse/transfer-kcpx-requests/{request_id}", headers=thukho_h,
                      json={"quantity": 9, "requested_transfer_date": None})
    assert upd3.status_code == 200, upd3.text
    assert upd3.json()["requested_transfer_date"] is None


def test_create_blocked_when_other_pending_request_would_exceed_stock(client, admin_h, thukho_h):
    """2 đề nghị pending trên CÙNG 1 lô, mỗi cái tạo ra đều hợp lệ riêng lẻ (tạo phiếu không khoá
    tồn ngay) nhưng cộng lại vượt tồn thật -> phải chặn NGAY lúc tạo đề nghị thứ 2, không để đến
    lúc duyệt mới báo lỗi (phát hiện thực tế 2026-09-24: DCKP-20260914-6BFD4 xin 50.000kg trong
    khi 1 đề nghị khác tạo trước đó đã rút mất phần tồn, chỉ lộ ra lúc duyệt)."""
    mat_id = _create_material(client, admin_h, "KCPX-DBL")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-DBL", mat_id, 100)
    r1 = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                     json={"lot_id": recv["lot_id"], "quantity": 60})
    assert r1.status_code == 201, r1.text

    # Đề nghị thứ 2 xin 50 -> 60 + 50 = 110 > 100 tồn thật -> phải bị chặn ngay lúc tạo.
    r2 = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                     json={"lot_id": recv["lot_id"], "quantity": 50})
    assert r2.status_code == 409, r2.text
    assert "40" in r2.json()["detail"]  # còn tối đa 40 (100-60)

    # Xin đúng phần còn lại (40) thì tạo được bình thường.
    r3 = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                     json={"lot_id": recv["lot_id"], "quantity": 40})
    assert r3.status_code == 201, r3.text


def test_update_blocked_when_raising_qty_would_exceed_stock_with_other_pending(client, admin_h, thukho_h):
    """Sửa SL của 1 đề nghị pending phải loại trừ CHÍNH nó khỏi "các đề nghị khác" khi tính tồn
    khả dụng, nhưng vẫn phải tính các đề nghị pending KHÁC trên cùng lô."""
    mat_id = _create_material(client, admin_h, "KCPX-DBL2")
    recv = _receive_lot(client, thukho_h, "KCPX-LOT-DBL2", mat_id, 100)
    client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
               json={"lot_id": recv["lot_id"], "quantity": 60})
    r2 = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                     json={"lot_id": recv["lot_id"], "quantity": 20})
    request_id_2 = r2.json()["request_id"]

    # Sửa đề nghị 2 lên 41 -> 60 + 41 = 101 > 100 -> chặn.
    bad = client.put(f"/api/warehouse/transfer-kcpx-requests/{request_id_2}", headers=thukho_h,
                     json={"quantity": 41})
    assert bad.status_code == 409, bad.text

    # Sửa xuống đúng phần còn lại (40) thì được (không tự chặn nhầm chính nó).
    ok = client.put(f"/api/warehouse/transfer-kcpx-requests/{request_id_2}", headers=thukho_h,
                    json={"quantity": 40})
    assert ok.status_code == 200, ok.text


def test_list_can_edit_bulk_differs_correctly_per_request(client, admin_h, thukho_h, kcs_h):
    """Audit hiệu năng 2026-12-02: _kcpx_can_edit tự db.get(MaterialLot, ...) riêng cho TỪNG phiếu
    (N+1, cùng lớp lỗi đã sửa ở _sang_ngang_dict/list_sang_ngang_requests). Sau khi gộp thành tra
    HÀNG LOẠT (lot_status_bulk), vẫn phải tính ĐÚNG RIÊNG cho từng phiếu — 2 phiếu cùng
    require_kcs=True nhưng 1 lô ĐÃ được KCS duyệt lại (can_edit=False, hết "chờ KCS") còn 1 lô vẫn
    đang chờ (can_edit=True) — không được lẫn/map sai lot_status giữa các dòng."""
    mat_id = _create_material(client, admin_h, "KCPX-BULK-CE")
    recv_a = _receive_lot(client, thukho_h, "KCPX-BULK-CE-A", mat_id, 50)
    recv_b = _receive_lot(client, thukho_h, "KCPX-BULK-CE-B", mat_id, 50)
    assert recv_a["status"] != "on_hold"   # không yêu cầu QC -> lô available ngay

    req_a = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                        json={"lot_id": recv_a["lot_id"], "quantity": 10, "require_kcs": True})
    assert req_a.status_code == 201, req_a.text
    req_b = client.post("/api/warehouse/transfer-kcpx-requests", headers=thukho_h,
                        json={"lot_id": recv_b["lot_id"], "quantity": 10, "require_kcs": True})
    assert req_b.status_code == 201, req_b.text
    lot_a = _get_lot(client, admin_h, recv_a["lot_id"])
    lot_b = _get_lot(client, admin_h, recv_b["lot_id"])
    assert lot_a["status"] == "on_hold" and lot_b["status"] == "on_hold"   # require_kcs=True -> ép hold ngay

    # KCS duyệt lại (release) RIÊNG lô A — lô B vẫn còn chờ.
    rel = client.post("/api/quality/hold", headers=kcs_h,
                      json={"scope_type": "lot", "scope_id": lot_a["lot_id"], "on_hold": False})
    assert rel.status_code == 200, rel.text

    listed = client.get("/api/warehouse/transfer-kcpx-requests", headers=thukho_h).json()
    row_a = next(x for x in listed if x["request_id"] == req_a.json()["request_id"])
    row_b = next(x for x in listed if x["request_id"] == req_b.json()["request_id"])
    assert row_a["can_edit"] is False   # lô A đã qua KCS -> hết "chờ KCS" -> không được sửa nữa
    assert row_b["can_edit"] is True    # lô B vẫn đang chờ KCS -> còn sửa được
