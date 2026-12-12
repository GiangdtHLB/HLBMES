"""Xuất sang ngang: hàng cập Kho công ty (receive() thường — tăng tồn công ty, ghi StockMovement
type=receipt) nhưng đích thực sự là Kho phân xưởng. Thủ kho công ty (thukho, warehouse.receive)
tạo đề nghị — CHƯA đổi vị trí lô; Thủ kho phân xưởng (vanhanh, warehouse.request) duyệt mới thật
sự chuyển (services/warehouse.py::create_sang_ngang/approve_sang_ngang/reject_sang_ngang/
undo_sang_ngang). Nếu vật tư có chỉ tiêu chất lượng bắt buộc, phân xưởng không duyệt được cho
tới khi KCS duyệt xong (lot rời ON_HOLD)."""

import os
import tempfile
from datetime import datetime, timedelta, timezone

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest
from fastapi.testclient import TestClient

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


def _get_lot_status(client, admin_h, lot_id):
    r = client.get(f"/api/lots/{lot_id}/qc-status", headers=admin_h)
    assert r.status_code == 200, r.text
    return r.json()


def test_create_sang_ngang_receipts_at_company_pending(client, admin_h, thukho_h):
    mat_id = _create_material(client, admin_h, "SNG-01")
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-01", "material_id": mat_id, "quantity": 100, "uom": "kg"})
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["status"] == "pending"
    assert req["quantity"] == 100

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_id"] == req["lot_id"])
    assert lot["location"] == "Kho công ty"  # chưa chuyển
    assert lot["quantity"] == 100
    assert lot["status"] == "available"


def test_vanhanh_cannot_create_thukho_cannot_approve(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "SNG-02")
    # vanhanh (scope_warehouse=phan_xuong) không tạo được — receive() chặn scope "Kho công ty".
    r = client.post("/api/warehouse/sang-ngang", headers=vanhanh_h,
                    json={"lot_code": "SNG-LOT-02", "material_id": mat_id, "quantity": 50, "uom": "kg"})
    assert r.status_code == 403, r.text

    r2 = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                     json={"lot_code": "SNG-LOT-02", "material_id": mat_id, "quantity": 50, "uom": "kg"})
    assert r2.status_code == 201, r2.text
    request_id = r2.json()["request_id"]

    # thukho (không có warehouse.request) không tự duyệt được đề nghị của chính mình.
    r3 = client.post(f"/api/warehouse/sang-ngang/{request_id}/approve", headers=thukho_h)
    assert r3.status_code == 403, r3.text


def test_approve_moves_lot_to_workshop(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "SNG-03")
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-03", "material_id": mat_id, "quantity": 30, "uom": "kg"})
    assert r.status_code == 201, r.text
    req = r.json()

    ap = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/approve", headers=vanhanh_h)
    assert ap.status_code == 200, ap.text
    assert ap.json()["status"] == "approved"

    lots = client.get("/api/lots", headers=admin_h).json()
    moved = [l for l in lots if l["lot_code"] == "SNG-LOT-03"]
    assert any("phân xưởng" in (l["location"] or "").lower() for l in moved)
    assert not any(l["location"] == "Kho công ty" and l["quantity"] > 0 for l in moved)

    # Duyệt lần 2 phải báo lỗi (đã xử lý).
    ap2 = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/approve", headers=vanhanh_h)
    assert ap2.status_code == 409, ap2.text


def test_reject_leaves_lot_at_company(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "SNG-04")
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-04", "material_id": mat_id, "quantity": 20, "uom": "kg"})
    req = r.json()
    rej = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/reject", headers=vanhanh_h,
                      json={"reason": "Sai vật tư"})
    assert rej.status_code == 200, rej.text
    assert rej.json()["status"] == "rejected"

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_code"] == "SNG-LOT-04")
    assert lot["location"] == "Kho công ty"
    assert lot["quantity"] == 20


def test_undo_after_approve_admin_only(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "SNG-05")
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-05", "material_id": mat_id, "quantity": 40, "uom": "kg"})
    req = r.json()
    client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/approve", headers=vanhanh_h)

    # vanhanh (không phải admin) không hoàn tác được sau khi đã duyệt.
    u1 = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/undo", headers=vanhanh_h)
    assert u1.status_code == 403, u1.text

    u2 = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/undo", headers=admin_h)
    assert u2.status_code == 200, u2.text
    assert u2.json()["status"] == "pending"

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_code"] == "SNG-LOT-05")
    assert lot["location"] == "Kho công ty"
    assert lot["quantity"] == 40


def test_undo_sang_ngang_blocked_when_lot_used_further(client, admin_h, thukho_h, vanhanh_h):
    """Sau khi duyệt (lô đã sang Kho phân xưởng), nếu lô đó đã bị xuất tiếp thì không thể hoàn
    tác xuất sang ngang nữa (yêu cầu người dùng 2026-09-21)."""
    mat_id = _create_material(client, admin_h, "SNG-USED")
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-USED", "material_id": mat_id, "quantity": 40, "uom": "kg"})
    req = r.json()
    ap = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/approve", headers=vanhanh_h)
    assert ap.status_code == 200, ap.text

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_code"] == "SNG-LOT-USED" and "phân xưởng" in (l["location"] or "").lower())

    iss = client.post("/api/warehouse/issue", headers=admin_h,
                      json={"lot_id": lot["lot_id"], "quantity": 15, "mode": "tu_do"})
    assert iss.status_code == 200, iss.text

    blocked = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/undo", headers=admin_h)
    assert blocked.status_code == 409, blocked.text


def test_qc_required_material_blocks_approve_until_kcs_release(client, admin_h, thukho_h, vanhanh_h, kcs_h):
    mat_id = _create_material(client, admin_h, "SNG-QC-01")
    p = client.post("/api/qc/parameters", headers=admin_h,
                    json={"code": "SNG_QC_PARAM", "name": "Độ ẩm", "unit": "%", "lsl": 3, "usl": 6})
    assert p.status_code == 201, p.text
    param_id = p.json()["param_id"]
    g = client.post("/api/qc/groups", headers=admin_h,
                    json={"code": "SNG-GRP-01", "name": "Chỉ tiêu sang ngang test"})
    assert g.status_code == 201, g.text
    group_id = g.json()["group_id"]
    it = client.post(f"/api/qc/groups/{group_id}/items", headers=admin_h,
                     json={"param_id": param_id, "mandatory": True})
    assert it.status_code == 201, it.text
    link = client.post(f"/api/materials/{mat_id}/qc-groups", headers=admin_h,
                       json={"group_id": group_id, "mandatory": True})
    assert link.status_code == 201, link.text

    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-QC-01", "material_id": mat_id, "quantity": 60, "uom": "kg"})
    assert r.status_code == 201, r.text
    req = r.json()
    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_id"] == req["lot_id"])
    assert lot["status"] == "on_hold"

    # Phân xưởng chưa duyệt được vì lô đang chờ KCS.
    blocked = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/approve", headers=vanhanh_h)
    assert blocked.status_code == 409, blocked.text
    assert "KCS" in blocked.json()["detail"]

    # KCS khai báo + duyệt (release) chỉ tiêu (dùng thukho để ghi kết quả — scope_qc="*" — mirror
    # test_material_qc.py: kcs chỉ được phân scope_qc cho vài param cụ thể, không phải param test).
    rec = client.post("/api/quality/results", headers=thukho_h,
                      json={"scope_type": "lot", "scope_id": lot["lot_id"], "parameter": "SNG_QC_PARAM",
                            "value": 4.5, "lower_limit": 3, "upper_limit": 6})
    assert rec.status_code == 201, rec.text
    rel = client.post("/api/quality/hold", headers=kcs_h,
                      json={"scope_type": "lot", "scope_id": lot["lot_id"], "on_hold": False})
    assert rel.status_code == 200, rel.text

    ap = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/approve", headers=vanhanh_h)
    assert ap.status_code == 200, ap.text
    assert ap.json()["status"] == "approved"


def test_update_pending_sang_ngang_adjusts_lot_quantity(client, admin_h, thukho_h):
    """Sửa đề nghị còn pending — quantity đổi cả trên request lẫn trên lô (tái dùng
    update_receipt), vì "Xuất sang ngang" bản chất là 1 lượt nhập kho có kèm phiếu chuyển."""
    mat_id = _create_material(client, admin_h, "SNG-06")
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-06", "material_id": mat_id, "quantity": 100, "uom": "kg"})
    req = r.json()
    assert req["can_edit"] is True

    upd = client.put(f"/api/warehouse/sang-ngang/{req['request_id']}", headers=thukho_h,
                     json={"quantity": 150, "reason": "Sửa lại số lượng"})
    assert upd.status_code == 200, upd.text
    assert upd.json()["quantity"] == 150
    assert upd.json()["reason"] == "Sửa lại số lượng"

    lots = client.get("/api/lots", headers=admin_h).json()
    lot = next(l for l in lots if l["lot_id"] == req["lot_id"])
    assert lot["quantity"] == 150


def test_delete_pending_sang_ngang_removes_lot(client, admin_h, thukho_h):
    mat_id = _create_material(client, admin_h, "SNG-07")
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-07", "material_id": mat_id, "quantity": 10, "uom": "kg"})
    req = r.json()

    dele = client.delete(f"/api/warehouse/sang-ngang/{req['request_id']}", headers=thukho_h)
    assert dele.status_code == 200, dele.text
    assert dele.json()["deleted"] is True

    after = client.get("/api/warehouse/sang-ngang", headers=admin_h).json()
    assert not any(x["request_id"] == req["request_id"] for x in after)
    lots = client.get("/api/lots", headers=admin_h).json()
    assert not any(l["lot_id"] == req["lot_id"] for l in lots)


def test_rejected_sang_ngang_still_editable_approved_is_not(client, admin_h, thukho_h, vanhanh_h):
    mat_id = _create_material(client, admin_h, "SNG-08")

    # Rejected -> vẫn sửa/xóa được (chưa move stock, đúng như đang pending).
    r1 = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                     json={"lot_code": "SNG-LOT-08A", "material_id": mat_id, "quantity": 5, "uom": "kg"})
    req1 = r1.json()
    rej = client.post(f"/api/warehouse/sang-ngang/{req1['request_id']}/reject", headers=vanhanh_h,
                      json={"reason": "test"})
    assert rej.status_code == 200, rej.text
    assert rej.json()["can_edit"] is True
    upd1 = client.put(f"/api/warehouse/sang-ngang/{req1['request_id']}", headers=thukho_h,
                      json={"quantity": 8})
    assert upd1.status_code == 200, upd1.text
    del1 = client.delete(f"/api/warehouse/sang-ngang/{req1['request_id']}", headers=thukho_h)
    assert del1.status_code == 200, del1.text

    # Approved -> KHÔNG còn sửa/xóa được (đã thật sự chuyển sang Kho phân xưởng).
    r2 = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                     json={"lot_code": "SNG-LOT-08B", "material_id": mat_id, "quantity": 7, "uom": "kg"})
    req2 = r2.json()
    ap2 = client.post(f"/api/warehouse/sang-ngang/{req2['request_id']}/approve", headers=vanhanh_h)
    assert ap2.status_code == 200, ap2.text
    assert ap2.json()["can_edit"] is False
    upd2 = client.put(f"/api/warehouse/sang-ngang/{req2['request_id']}", headers=thukho_h,
                      json={"quantity": 9})
    assert upd2.status_code == 409, upd2.text
    del2 = client.delete(f"/api/warehouse/sang-ngang/{req2['request_id']}", headers=thukho_h)
    assert del2.status_code == 409, del2.text


def test_resubmit_rejected_sang_ngang_goes_back_to_pending(client, admin_h, thukho_h, vanhanh_h):
    """Bị từ chối -> Sửa lại số lượng sai -> Gửi lại -> về "pending" -> phân xưởng duyệt lại
    được bình thường. Đây là mắt xích còn thiếu trước đây: Sửa không tự đưa đề nghị về pending,
    phải có bước "Gửi lại" riêng (services/warehouse.py::resubmit_sang_ngang)."""
    mat_id = _create_material(client, admin_h, "SNG-09")
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-09", "material_id": mat_id, "quantity": 20, "uom": "kg"})
    req = r.json()

    rej = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/reject", headers=vanhanh_h,
                      json={"reason": "Sai số lượng"})
    assert rej.status_code == 200, rej.text
    assert rej.json()["status"] == "rejected"
    assert rej.json()["rejected_by"] == "vanhanh"

    # Gửi lại khi còn "pending" (chưa bị từ chối) phải báo lỗi rõ ràng — thử với 1 request khác.
    r_pending = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                            json={"lot_code": "SNG-LOT-09B", "material_id": mat_id, "quantity": 5, "uom": "kg"})
    req_pending = r_pending.json()
    bad2 = client.post(f"/api/warehouse/sang-ngang/{req_pending['request_id']}/resubmit", headers=thukho_h)
    assert bad2.status_code == 409, bad2.text

    # Sửa lại số lượng đúng, rồi Gửi lại -> về pending, xoá sạch dấu vết từ chối cũ.
    upd = client.put(f"/api/warehouse/sang-ngang/{req['request_id']}", headers=thukho_h,
                     json={"quantity": 25, "reason": "Đã sửa đúng số lượng"})
    assert upd.status_code == 200, upd.text

    resub = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/resubmit", headers=thukho_h)
    assert resub.status_code == 200, resub.text
    body = resub.json()
    assert body["status"] == "pending"
    assert body["rejected_by"] is None
    assert body["rejected_at"] is None
    assert body["reject_reason"] is None
    assert body["quantity"] == 25

    # Phân xưởng giờ duyệt lại được bình thường.
    ap = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/approve", headers=vanhanh_h)
    assert ap.status_code == 200, ap.text
    assert ap.json()["status"] == "approved"

    lots = client.get("/api/lots", headers=admin_h).json()
    moved = [l for l in lots if l["lot_code"] == "SNG-LOT-09"]
    assert any("phân xưởng" in (l["location"] or "").lower() and l["quantity"] == 25 for l in moved)

    # Gửi lại 1 đề nghị đã approved phải báo lỗi (không còn ý nghĩa).
    bad3 = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/resubmit", headers=thukho_h)
    assert bad3.status_code == 409, bad3.text


def test_approve_uses_declared_received_at_as_transfer_ts(client, admin_h, thukho_h, vanhanh_h):
    """Giao dịch transfer khi Duyệt phải dùng ĐÚNG "Ngày xuất sang ngang" đã khai (received_at,
    ts của receipt gốc) làm ts hiệu lực — KHÔNG phải lúc thật sự bấm Duyệt — để vật tư coi như đã
    "vào" Kho phân xưởng kể từ ngày đó trong tính năng xem tồn kho theo 1 ngày (as-of). Yêu cầu
    người dùng 2026-09-09: xác nhận chọn hướng này thay vì giữ nguyên ts=lúc duyệt thật."""
    mat_id = _create_material(client, admin_h, "SNG-10")
    declared = (datetime.now(timezone.utc) - timedelta(days=3)).replace(microsecond=0)
    r = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                    json={"lot_code": "SNG-LOT-10", "material_id": mat_id, "quantity": 70, "uom": "kg",
                          "received_at": declared.isoformat()})
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["received_at"][:19] == declared.isoformat()[:19]

    ap = client.post(f"/api/warehouse/sang-ngang/{req['request_id']}/approve", headers=vanhanh_h)
    assert ap.status_code == 200, ap.text
    movement_id = ap.json()["movement_id"]

    movements = client.get("/api/warehouse/movements?movement_type=transfer&mode=sang_ngang&limit=500",
                           headers=admin_h).json()
    mv = next(m for m in movements if m["movement_id"] == movement_id)
    # ts của giao dịch transfer = đúng ngày đã khai — KHÔNG phải utcnow() lúc bấm Duyệt.
    assert mv["ts"][:19] == declared.isoformat()[:19]

    # "Xem tồn kho theo 1 ngày" ở Kho phân xưởng: as_of = trước 1 ngày so ngày đã khai -> CHƯA
    # thấy; as_of = đúng ngày đã khai -> ĐÃ thấy (vật tư coi như về kho từ ngày đó, không phải
    # ngày Duyệt thật).
    before = (declared - timedelta(hours=1)).isoformat()
    at_declared = (declared + timedelta(hours=1)).isoformat()
    lots_before = client.get("/api/warehouse/stock/as-of/lots",
                             params={"as_of": before, "location": "Kho phân xưởng"}, headers=admin_h).json()
    lots_after = client.get("/api/warehouse/stock/as-of/lots",
                            params={"as_of": at_declared, "location": "Kho phân xưởng"}, headers=admin_h).json()
    assert not any(l["lot_code"] == "SNG-LOT-10" for l in lots_before)
    assert any(l["lot_code"] == "SNG-LOT-10" and l["quantity"] == 70 for l in lots_after)


def test_list_sang_ngang_received_at_bulk_matches_per_request_with_distinct_dates(
        client, admin_h, thukho_h, vanhanh_h):
    """Audit hiệu năng 2026-12-02: list_sang_ngang_requests tự tải HÀNG LOẠT received_at (ts của
    StockMovement receipt gốc) cho cả trang thay vì mỗi phiếu 1 truy vấn riêng (N+1, đứng thứ 2
    trong các API chậm nhất module "Kho NVL công ty", 1,4s cho ~500 phiếu). Dựng 2 phiếu với
    received_at KHÁC NHAU, xác nhận list trả ĐÚNG RIÊNG cho từng phiếu (không lẫn/map sai)."""
    mat_id = _create_material(client, admin_h, "SNG-BULK-RA")
    declared_a = (datetime.now(timezone.utc) - timedelta(days=9)).replace(microsecond=0)
    declared_b = (datetime.now(timezone.utc) - timedelta(days=4)).replace(microsecond=0)
    ra = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                     json={"lot_code": "SNG-BULK-RA-A", "material_id": mat_id, "quantity": 10, "uom": "kg",
                          "received_at": declared_a.isoformat()})
    assert ra.status_code == 201, ra.text
    rb = client.post("/api/warehouse/sang-ngang", headers=thukho_h,
                     json={"lot_code": "SNG-BULK-RA-B", "material_id": mat_id, "quantity": 20, "uom": "kg",
                          "received_at": declared_b.isoformat()})
    assert rb.status_code == 201, rb.text

    listed = client.get("/api/warehouse/sang-ngang", headers=admin_h).json()
    row_a = next(x for x in listed if x["request_id"] == ra.json()["request_id"])
    row_b = next(x for x in listed if x["request_id"] == rb.json()["request_id"])
    assert row_a["received_at"][:19] == declared_a.isoformat()[:19]
    assert row_b["received_at"][:19] == declared_b.isoformat()[:19]
