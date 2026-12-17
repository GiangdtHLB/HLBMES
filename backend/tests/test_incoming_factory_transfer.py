"""Điều chuyển liên nhà máy — chiều NHẬN THẬT (2 CSDL tách biệt, nối qua MES_SITES, mirror
test_multi_site.py) — yêu cầu người dùng 2026-12-13: "Điều chuyển giữa 2 nhà máy ở kho NVL công
ty... vẫn phải điền lại chỉ tiêu theo Hạ Long... phải được KCS ký, thủ kho ký xác nhận thì vật
tư đó mới về kho", quyết định "Chưa tồn tại thì chặn luôn" + "Cho phép đích từ chối/hủy... chỉ
admin mới hoàn tác được".

Kịch bản: "default" (mô phỏng Đông Mai) điều chuyển sang "hl" (mô phỏng Hạ Long, CSDL RIÊNG,
FactoryLocation.site_code="hl"). Kiểm tra:
1. FactoryLocation CHƯA khai site_code -> hành vi CŨ y hệt (chỉ xuất kho có gắn nhãn, không
   tạo gì bên đích) — không phá vỡ test_transfer_two_way.py.
2. FactoryLocation CÓ site_code nhưng vật tư CHƯA có ở đích -> chặn hẳn, KHÔNG trừ tồn nguồn.
3. Đồng bộ danh mục NVL xong -> điều chuyển thành công, tạo đúng 1 dòng "chờ nhận" bên CSDL
   "hl" (đọc qua API sau khi /select-site sang "hl").
4. "Nhận kho" dòng chờ nhận -> tạo MaterialLot MỚI bên "hl" (mã lô mới, không trùng mã lô
   nguồn), đi qua đúng receive()/HOLD nếu vật tư cần KCS duyệt.
5. Nguồn "Hoàn tác" sau khi đích đã "received" -> bị chặn hẳn.
6. Nguồn "Hoàn tác" khi còn "pending" -> cho hoàn tác, dòng chờ nhận bên đích tự chuyển
   "cancelled".
7. Đích "Từ chối" dòng chờ nhận còn pending -> đổi trạng thái "rejected", không đụng gì bên
   nguồn (phải tự Hoàn tác riêng).
"""

import json
import os
import tempfile

_TMP_DEFAULT = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TMP_HL = tempfile.NamedTemporaryFile(suffix=".db", delete=False)

os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP_DEFAULT.name}"
os.environ["MES_SITES"] = json.dumps([
    {"code": "hl", "label": "Nhà Máy Hạ Long", "database_url": f"sqlite:///{_TMP_HL.name}"},
])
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


def _select_site(client, h, site):
    r = client.post("/api/auth/select-site", headers=h, json={"site": site})
    assert r.status_code == 200, r.text


def _create_material(client, h, code):
    r = client.post("/api/materials", headers=h,
                    json={"code": code, "name": f"Vật tư {code}", "uom": "kg", "category": "other"})
    assert r.status_code == 201, r.text
    return r.json()["material_id"]


def _create_factory(client, h, code, name, site_code=None):
    r = client.post("/api/factory-locations", headers=h,
                    json={"code": code, "name": name, "site_code": site_code})
    assert r.status_code == 201, r.text
    return r.json()["factory_id"]


def test_transfer_without_site_code_unchanged_old_behavior(client, admin_h):
    """FactoryLocation KHÔNG khai site_code (nhà máy ngoài hệ thống) — điều chuyển vẫn CHỈ là
    xuất kho có gắn nhãn, không tạo gì bên đích (mirror test_transfer_two_way.py)."""
    _select_site(client, admin_h, "default")
    factory_id = _create_factory(client, admin_h, "EXT-01", "Nhà máy ngoài hệ thống")
    mat_id = _create_material(client, admin_h, "IFT-EXT")
    rc = client.post("/api/warehouse/receive", headers=admin_h,
                     json={"lot_code": "LOT-IFT-EXT", "material_id": mat_id, "quantity": 30, "uom": "kg"})
    assert rc.status_code == 200, rc.text
    lot_id = rc.json()["lot_id"]
    r = client.post("/api/warehouse/transfer-to-factory", headers=admin_h,
                    json={"lot_id": lot_id, "quantity": 30, "factory_id": factory_id})
    assert r.status_code == 200, r.text
    lots = client.get("/api/lots", headers=admin_h).json()
    assert next(l for l in lots if l["lot_id"] == lot_id)["quantity"] == 0


def test_transfer_blocked_when_material_missing_at_destination(client, admin_h):
    """Quyết định người dùng 2026-12-13: "Chưa tồn tại thì chặn luôn" — vật tư CHƯA đồng bộ sang
    "hl" thì điều chuyển bị chặn hẳn, KHÔNG trừ tồn bên nguồn."""
    _select_site(client, admin_h, "default")
    factory_id = _create_factory(client, admin_h, "HL-01", "Nhà Máy Hạ Long", site_code="hl")
    mat_id = _create_material(client, admin_h, "IFT-NOSYNC")
    rc = client.post("/api/warehouse/receive", headers=admin_h,
                     json={"lot_code": "LOT-IFT-NOSYNC", "material_id": mat_id, "quantity": 40, "uom": "kg"})
    assert rc.status_code == 200, rc.text
    lot_id = rc.json()["lot_id"]

    r = client.post("/api/warehouse/transfer-to-factory", headers=admin_h,
                    json={"lot_id": lot_id, "quantity": 40, "factory_id": factory_id})
    assert r.status_code == 409, r.text
    assert "chưa có trong danh mục" in r.json()["detail"].lower() or "chưa có" in r.json()["detail"]

    lots = client.get("/api/lots", headers=admin_h).json()
    assert next(l for l in lots if l["lot_id"] == lot_id)["quantity"] == 40, "không được trừ tồn khi bị chặn"


def test_transfer_creates_pending_row_at_destination_then_receive_flow(client, admin_h):
    _select_site(client, admin_h, "default")
    factory_id = _create_factory(client, admin_h, "HL-02", "Nhà Máy Hạ Long 2", site_code="hl")
    mat_id = _create_material(client, admin_h, "IFT-FULL")
    rc = client.post("/api/warehouse/receive", headers=admin_h,
                     json={"lot_code": "LOT-IFT-FULL", "material_id": mat_id, "quantity": 50, "uom": "kg"})
    assert rc.status_code == 200, rc.text
    lot_id = rc.json()["lot_id"]

    sync = client.post("/api/materials/sync-sites", headers=admin_h,
                       json={"material_ids": [mat_id], "target_sites": ["hl"]})
    assert sync.status_code == 200, sync.text
    assert sync.json()["results"][0]["created"] == ["IFT-FULL"]

    r = client.post("/api/warehouse/transfer-to-factory", headers=admin_h,
                    json={"lot_id": lot_id, "quantity": 50, "factory_id": factory_id, "reason": "Hỗ trợ Hạ Long"})
    assert r.status_code == 200, r.text
    movement_id = r.json()["movement_id"]
    lots = client.get("/api/lots", headers=admin_h).json()
    assert next(l for l in lots if l["lot_id"] == lot_id)["quantity"] == 0

    _select_site(client, admin_h, "hl")
    pending = client.get("/api/warehouse/incoming-transfers", headers=admin_h, params={"status": "pending"}).json()
    row = next(p for p in pending if p["source_movement_id"] == movement_id)
    assert row["material_code"] == "IFT-FULL"
    assert row["quantity"] == 50
    assert row["source_site_code"] == "default"

    recv = client.post(f"/api/warehouse/incoming-transfers/{row['transfer_id']}/receive",
                       headers=admin_h, json={})
    assert recv.status_code == 200, recv.text
    new_lot_id = recv.json()["lot_id"]
    assert new_lot_id != lot_id, "phải sinh lô MỚI bên đích, không dùng lại lot_id nguồn"
    hl_lots = client.get("/api/lots", headers=admin_h).json()
    hl_lot = next(l for l in hl_lots if l["lot_id"] == new_lot_id)
    assert hl_lot["quantity"] == 50

    row2 = client.get("/api/warehouse/incoming-transfers", headers=admin_h).json()
    row2 = next(p for p in row2 if p["transfer_id"] == row["transfer_id"])
    assert row2["status"] == "received"

    # đã nhận kho -> nguồn KHÔNG hoàn tác được nữa.
    _select_site(client, admin_h, "default")
    undo = client.post(f"/api/warehouse/movements/{movement_id}/undo-issue", headers=admin_h)
    assert undo.status_code == 409, undo.text
    assert "đã nhận kho" in undo.json()["detail"].lower()


def test_undo_while_pending_cancels_destination_row(client, admin_h):
    _select_site(client, admin_h, "default")
    factory_id = _create_factory(client, admin_h, "HL-03", "Nhà Máy Hạ Long 3", site_code="hl")
    mat_id = _create_material(client, admin_h, "IFT-UNDO")
    rc = client.post("/api/warehouse/receive", headers=admin_h,
                     json={"lot_code": "LOT-IFT-UNDO", "material_id": mat_id, "quantity": 20, "uom": "kg"})
    lot_id = rc.json()["lot_id"]
    client.post("/api/materials/sync-sites", headers=admin_h,
               json={"material_ids": [mat_id], "target_sites": ["hl"]})
    r = client.post("/api/warehouse/transfer-to-factory", headers=admin_h,
                    json={"lot_id": lot_id, "quantity": 20, "factory_id": factory_id})
    movement_id = r.json()["movement_id"]

    undo = client.post(f"/api/warehouse/movements/{movement_id}/undo-issue", headers=admin_h)
    assert undo.status_code == 200, undo.text
    lots = client.get("/api/lots", headers=admin_h).json()
    assert next(l for l in lots if l["lot_id"] == lot_id)["quantity"] == 20

    _select_site(client, admin_h, "hl")
    rows = client.get("/api/warehouse/incoming-transfers", headers=admin_h).json()
    row = next(p for p in rows if p["source_movement_id"] == movement_id)
    assert row["status"] == "cancelled"


def test_destination_can_reject_pending_row(client, admin_h):
    _select_site(client, admin_h, "default")
    factory_id = _create_factory(client, admin_h, "HL-04", "Nhà Máy Hạ Long 4", site_code="hl")
    mat_id = _create_material(client, admin_h, "IFT-REJ")
    rc = client.post("/api/warehouse/receive", headers=admin_h,
                     json={"lot_code": "LOT-IFT-REJ", "material_id": mat_id, "quantity": 15, "uom": "kg"})
    lot_id = rc.json()["lot_id"]
    client.post("/api/materials/sync-sites", headers=admin_h,
               json={"material_ids": [mat_id], "target_sites": ["hl"]})
    r = client.post("/api/warehouse/transfer-to-factory", headers=admin_h,
                    json={"lot_id": lot_id, "quantity": 15, "factory_id": factory_id})
    movement_id = r.json()["movement_id"]

    _select_site(client, admin_h, "hl")
    pending = client.get("/api/warehouse/incoming-transfers", headers=admin_h, params={"status": "pending"}).json()
    row = next(p for p in pending if p["source_movement_id"] == movement_id)

    denied = client.post(f"/api/warehouse/incoming-transfers/{row['transfer_id']}/reject",
                         headers=admin_h, json={"reason": ""})
    assert denied.status_code == 409, denied.text

    rej = client.post(f"/api/warehouse/incoming-transfers/{row['transfer_id']}/reject",
                      headers=admin_h, json={"reason": "Sai số lượng thực tế"})
    assert rej.status_code == 200, rej.text
    assert rej.json()["status"] == "rejected"

    # nguồn KHÔNG tự động đổi gì — vẫn phải tự "Hoàn tác" riêng (giao dịch 1 chiều, không 2 pha).
    _select_site(client, admin_h, "default")
    undo = client.post(f"/api/warehouse/movements/{movement_id}/undo-issue", headers=admin_h)
    assert undo.status_code == 200, undo.text
