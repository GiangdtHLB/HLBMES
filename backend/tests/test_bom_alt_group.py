"""Test dòng BOM (Công thức) khai qua Nhóm vật tư thay thế (alt_group_code, models/master.py::
MaterialAltGroup) thay vì 1 material_code cụ thể — trước đây bom.py::compare_batch/availability/
availability_with_alternates/ceiling_for_material chỉ đọc thẳng m.get("material_code") nên dòng
kiểu này luôn ra "Vật tư" RỖNG (material_code=None) ở bảng Định mức↔Thực tế/Gợi ý cấp liệu, và
services/dispense.py không tìm được lô nào để cấp (Material.code == group_code không khớp gì).
Xem services/bom.py::_expand_materials/codes_for_dispense, services/dispense.py::_fefo_lots.
"""

import os
import tempfile
from datetime import datetime, timedelta

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app import seed as seed_mod
from app.common import utcnow


@pytest.fixture(scope="module", autouse=True)
def _seeded():
    seed_mod.seed()
    yield


@pytest.fixture(scope="module")
def client(_seeded):
    # Rà soát 2026-12 (hậu "ultrareview"): phải khai rõ phụ thuộc _seeded — file này còn có
    # fixture autouse khác ở scope "function" (_cleanup_dangling_batches, phụ thuộc client/
    # admin_h); khi đó thứ tự khởi tạo fixture của pytest không còn đảm bảo _seeded (autouse,
    # scope "module", KHÔNG khai tham số) chạy trước client/admin_h cùng scope — pytest xếp
    # theo thứ tự fixture được "khám phá" trong đồ thị phụ thuộc, không chỉ theo scope. Thiếu
    # dòng này, login ở admin_h có thể chạy trước seed_mod.seed() → "no such table: app_user".
    return TestClient(app)


def _login(client, u, p):
    r = client.post("/api/auth/login", json={"username": u, "password": p})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture(scope="module")
def admin_h(client):
    return _login(client, "admin", "AdminTest123")


@pytest.fixture(autouse=True)
def _cleanup_dangling_batches(client, admin_h):
    """DB tạm dùng chung cả file (module-scope) — nhiều test trong file này để mẻ dở dang
    (kịch bản cấp liệu 1 phần/vẫn thiếu). Điều kiện cấp liệu mở rộng 2026-09-16 (services/
    dispense.py::_assert_dispensable) giờ chặn theo CẢ planned/ready/running/held (không chỉ
    running/held như trước) — mẻ dở dang của test TRƯỚC sẽ chặn oan mẻ của test SAU nếu không
    dọn. Hủy MỌI mẻ còn ở trạng thái chưa chốt SAU KHI mỗi test chạy xong (teardown, không phải
    trước) để không ảnh hưởng các test tự tạo NHIỀU mẻ cùng lúc trong chính nó."""
    yield
    batches = client.get("/api/batches", headers=admin_h).json()
    for b in batches:
        if b["state"] in ("planned", "ready", "running", "held"):
            client.post(f"/api/batches/{b['batch_id']}/transition", headers=admin_h,
                        json={"target": "cancelled"})


def _new_material(client, admin_h, suffix):
    r = client.post("/api/materials", headers=admin_h,
                    json={"code": f"AG-{suffix}", "name": f"Vật tư nhóm {suffix}", "uom": "kg"})
    assert r.status_code == 201, r.text
    return r.json()["material_id"], r.json()["code"]


def _receive_workshop_lot(client, admin_h, material_id, qty, days_to_expiry=30, received_at=None):
    payload = {"material_id": material_id, "quantity": qty, "uom": "kg", "location": "Kho phân xưởng",
              "expiry": (utcnow() + timedelta(days=days_to_expiry)).isoformat()}
    if received_at is not None:
        payload["received_at"] = received_at.isoformat()
    r = client.post("/api/warehouse/receive", headers=admin_h, json=payload)
    assert r.status_code == 200, r.text
    return r.json()["lot_id"]


@pytest.fixture(scope="module")
def group(client, admin_h):
    """Nhóm vật tư thay thế "Malt test" gồm 2 mã cụ thể — dòng BOM chỉ khai qua nhóm này,
    không quan tâm xuất mã nào (mirror "Malt Úc rời/bao" ở models/master.py::MaterialAltGroup)."""
    mid1, code1 = _new_material(client, admin_h, "M1")
    mid2, code2 = _new_material(client, admin_h, "M2")
    g = client.post("/api/material-alt-groups", headers=admin_h, json={
        "code": "AG-GROUP-01", "name": "Malt test (nhóm)", "member_material_ids": [mid1, mid2],
        "unit": "kg", "selection_mode": "single"})
    assert g.status_code == 201, g.text
    return {"group_code": "AG-GROUP-01", "mid1": mid1, "code1": code1, "mid2": mid2, "code2": code2}


def _recipe_version_group(client, admin_h, suffix, group_code, qty, base_qty=100):
    bt = client.post("/api/beer-types", headers=admin_h,
                     json={"code": f"BT-AG-{suffix}", "name": f"Loại AG {suffix}"})
    assert bt.status_code == 201, bt.text
    r = client.post("/api/recipes", headers=admin_h,
                    json={"code": f"CT-AG-{suffix}", "name": "Test recipe alt group",
                         "beer_type_id": bt.json()["beer_type_id"]})
    assert r.status_code == 201, r.text
    recipe_id = r.json()["recipe_id"]
    prod = client.post("/api/products", headers=admin_h,
                       json={"code": f"PRD-AG-{suffix}", "name": f"Dịch AG {suffix}", "uom": "L",
                            "beer_type_id": bt.json()["beer_type_id"]})
    assert prod.status_code == 201, prod.text
    v = client.post(f"/api/recipes/{recipe_id}/versions", headers=admin_h,
                    json={"base_qty": base_qty, "base_uom": "L", "product_id": prod.json()["product_id"],
                         "materials": [{"alt_group_code": group_code, "qty": qty, "uom": "kg", "tol_pct": 0}]})
    assert v.status_code == 201, v.text
    version_id = v.json()["version_id"]
    for target in ("review", "approved", "effective"):
        t = client.post(f"/api/recipes/versions/{version_id}/transition", headers=admin_h,
                        json={"target": target})
        assert t.status_code == 200, t.text
    return version_id


def _new_batch(client, admin_h, version_id, planned_qty, suffix, allow_shortage=True):
    # seed.py cố tình để mẻ demo "9002" ở trạng thái "running, chưa cấp liệu lần nào" — với điều
    # kiện cấp liệu mới (2026-09-15, _assert_dispensable), mẻ test tạo SAU 9002 sẽ bị chặn cấp
    # liệu (suggest/dispense) nếu không hủy 9002 trước (idempotent — gọi lại nhiều lần vô hại).
    batches = client.get("/api/batches", headers=admin_h).json()
    b9002 = next((b for b in batches if b.get("batch_code") == "9002"), None)
    if b9002 and b9002["state"] in ("running", "held"):
        c = client.post(f"/api/batches/{b9002['batch_id']}/transition", headers=admin_h,
                        json={"target": "cancelled"})
        assert c.status_code == 200, c.text
    oid = client.get("/api/brewing/orders", headers=admin_h).json()[0]["brew_order_id"]
    b = client.post("/api/batches", headers=admin_h,
                    json={"order_id": oid, "recipe_version_id": version_id,
                         "planned_qty": planned_qty,   # batch_code: để tự sinh (giờ bắt buộc số nguyên)
                         "allow_shortage": allow_shortage})
    assert b.status_code == 201, b.text
    batch_id = b.json()["batch_id"]
    # Điều kiện cấp liệu mới cũng chặn khi chưa có start_at — set SAU khi test đã nhận lô trước đó
    # (nếu có), để tồn kho phân xưởng đối chiếu TẠI thời điểm bắt đầu mẻ vẫn thấy đủ.
    s = client.post(f"/api/batches/{batch_id}/start", headers=admin_h,
                    json={"start_at": utcnow().isoformat()})
    assert s.status_code == 200, s.text
    return batch_id


def test_bom_line_shows_group_name_not_blank(client, admin_h, group):
    version_id = _recipe_version_group(client, admin_h, "BOM01", group["group_code"], qty=10)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="BOM01")

    bom = client.get(f"/api/batches/{batch_id}/bom", headers=admin_h).json()
    assert len(bom["lines"]) == 1
    line = bom["lines"][0]
    assert line["material_code"] == group["group_code"]   # KHÔNG còn None/rỗng
    assert line["material_name"] == "Malt test (nhóm)"
    assert line["planned"] == 10.0


def test_suggest_and_dispense_across_group_members(client, admin_h, group):
    """Nhóm "dùng nhiều mã cùng lúc" (bare group, không member_qty) hiện THÀNH 2 DÒNG riêng
    (1/thành viên) trong gợi ý — để người dùng tự do phân bổ số lượng/lô qua từng mã — vẫn gợi
    ý trước theo FIFO chung (gộp tồn mọi thành viên), tổng 2 dòng không vượt định mức chung."""
    # Chỉ mã thành viên thứ 2 có tồn ở Kho phân xưởng — gợi ý vẫn phải tìm ra được (group-aware).
    lot_id = _receive_workshop_lot(client, admin_h, group["mid2"], 15)
    version_id = _recipe_version_group(client, admin_h, "SUG01", group["group_code"], qty=10)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="SUG01")

    sug = client.get(f"/api/dispense/{batch_id}/suggest", headers=admin_h).json()
    assert len(sug["lines"]) == 2
    codes = {l["material_code"] for l in sug["lines"]}
    assert codes == {group["code1"], group["code2"]}
    line1 = next(l for l in sug["lines"] if l["material_code"] == group["code1"])
    line2 = next(l for l in sug["lines"] if l["material_code"] == group["code2"])
    assert line1["group_code"] == group["group_code"] == line2["group_code"]
    assert line1["need"] == 10.0 == line2["need"]   # định mức chung của cả nhóm, hiện trên cả 2 dòng
    assert line1["shortfall"] == 0.0 == line2["shortfall"]   # đủ tồn chung -> cả 2 dòng cùng "đủ"
    assert line1["picks"] == []   # mã 1 không có tồn -> FIFO chung tự động phân hết cho mã 2
    assert [p["lot_id"] for p in line2["picks"]] == [lot_id]

    apply = client.post(f"/api/dispense/{batch_id}", headers=admin_h, json={
        "lines": [{"material_code": group["group_code"], "lot_id": lot_id, "quantity": 10}]})
    assert apply.status_code == 200, apply.text

    lots = {l["lot_id"]: l["quantity"] for l in client.get("/api/lots", headers=admin_h).json()}
    assert lots[lot_id] == 5.0

    # Sổ cái cấp liệu ghi mã THẬT (code2), không phải mã nhóm.
    hist = client.get(f"/api/dispense?batch_id={batch_id}", headers=admin_h).json()
    assert hist[0]["lines"][0]["material_code"] == group["code2"]

    # Bảng Định mức↔Thực tế (màn Cấp liệu) cũng hiện đúng mã THẬT + mã lô + FIFO, không phải mã
    # nhóm (xem services/dispense.py::batch_dispense_summary).
    summary = client.get(f"/api/dispense/{batch_id}/summary", headers=admin_h).json()
    assert len(summary) == 1
    row = summary[0]
    assert row["material_code"] == group["code2"]
    assert row["actual"] == 10.0
    assert row["lot_codes"] == [hist[0]["lines"][0]["lot_code"]]
    assert row["fifo_ok"] is True
    assert row["planned"] == 10.0

    bom = client.get(f"/api/batches/{batch_id}/bom", headers=admin_h).json()
    line_bom = bom["lines"][0]
    assert line_bom["actual"] == 10.0 and line_bom["status"] == "dat"


def test_dispense_consumes_from_either_member_and_ceiling_shared_across_group(client, admin_h, group):
    """Ngưỡng vượt định mức BOM tính CHUNG cho cả nhóm — tiêu thụ 6kg qua mã 1 rồi cố tiêu thụ
    thêm 6kg qua mã 2 (tổng 12kg > định mức 10kg) phải bị chặn, dù mỗi mã riêng lẻ mới dùng 6kg."""
    lot1 = _receive_workshop_lot(client, admin_h, group["mid1"], 20)
    lot2 = _receive_workshop_lot(client, admin_h, group["mid2"], 20)
    version_id = _recipe_version_group(client, admin_h, "CEIL01", group["group_code"], qty=10)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="CEIL01")

    first = client.post(f"/api/batches/{batch_id}/consume", headers=admin_h,
                        json={"lot_id": lot1, "quantity": 6})
    assert first.status_code == 200, first.text

    over = client.post(f"/api/batches/{batch_id}/consume", headers=admin_h,
                       json={"lot_id": lot2, "quantity": 6})
    assert over.status_code == 409, over.text
    assert "Vượt định mức" in over.json()["detail"]

    allowed = client.post(f"/api/batches/{batch_id}/consume", headers=admin_h,
                          json={"lot_id": lot2, "quantity": 6, "allow_over": True})
    assert allowed.status_code == 200, allowed.text


def test_adjust_actual_refunds_across_group_members(client, admin_h, group):
    lot1 = _receive_workshop_lot(client, admin_h, group["mid1"], 20)
    version_id = _recipe_version_group(client, admin_h, "ADJ01", group["group_code"], qty=10)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="ADJ01")

    consume = client.post(f"/api/batches/{batch_id}/consume", headers=admin_h,
                          json={"lot_id": lot1, "quantity": 8})
    assert consume.status_code == 200, consume.text

    # Sửa Thực tế (qua mã NHÓM) về 3kg -> phải hoàn lại đúng 5kg cho lot1 (đã tiêu thụ qua mã 1).
    adj = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h, json={
        "material_code": group["group_code"], "new_actual": 3, "reason": "test hoàn lại qua nhóm"})
    assert adj.status_code == 200, adj.text

    lots = {l["lot_id"]: l["quantity"] for l in client.get("/api/lots", headers=admin_h).json()}
    assert lots[lot1] == 17.0   # 20 - 8 + 5

    bom = client.get(f"/api/batches/{batch_id}/bom", headers=admin_h).json()
    assert bom["lines"][0]["actual"] == 3.0


def test_adjust_actual_refunds_via_member_code_not_just_own_lot_history(client, admin_h, group):
    """Bug thực tế 2026-10-11 (mẻ 2664): tiêu thụ qua 2 mã THÀNH VIÊN khác nhau (lot1 qua code1,
    lot2 qua code2) rồi "Xóa"/giảm Thực tế gọi adjust BẰNG MÃ THÀNH VIÊN (không phải mã nhóm) —
    `current` tính GỘP CẢ NHÓM (13 = 8+5) nhưng refund_codes TRƯỚC ĐÂY chỉ tìm lịch sử tiêu thụ
    của RIÊNG mã thành viên đó (code2: chỉ 5) -> báo thiếu lịch sử hoàn lại dù dữ liệu đủ. Xem
    bom.py::match_codes_for_material."""
    lot1 = _receive_workshop_lot(client, admin_h, group["mid1"], 20)
    lot2 = _receive_workshop_lot(client, admin_h, group["mid2"], 20)
    version_id = _recipe_version_group(client, admin_h, "ADJ02", group["group_code"], qty=20)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="ADJ02")

    c1 = client.post(f"/api/batches/{batch_id}/consume", headers=admin_h,
                     json={"lot_id": lot1, "quantity": 8})
    assert c1.status_code == 200, c1.text
    c2 = client.post(f"/api/batches/{batch_id}/consume", headers=admin_h,
                     json={"lot_id": lot2, "quantity": 5})
    assert c2.status_code == 200, c2.text

    # Giảm Thực tế về 0 BẰNG MÃ THÀNH VIÊN code2 -> phải hoàn lại ĐÚNG 8kg cho lot1 (tiêu qua
    # code1) + 5kg cho lot2 (tiêu qua code2), không được báo thiếu lịch sử.
    adj = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h, json={
        "material_code": group["code2"], "new_actual": 0, "reason": "test hoàn lại qua mã thành viên"})
    assert adj.status_code == 200, adj.text

    lots = {l["lot_id"]: l["quantity"] for l in client.get("/api/lots", headers=admin_h).json()}
    assert lots[lot1] == 20.0
    assert lots[lot2] == 20.0

    bom = client.get(f"/api/batches/{batch_id}/bom", headers=admin_h).json()
    assert bom["lines"][0]["actual"] == 0.0


def test_suggest_group_rows_ordered_by_fefo_pick_not_by_declared_code_order(client, admin_h):
    """Yêu cầu người dùng 2026-10-11 (mẻ 2664): các dòng thành viên của 1 Nhóm vật tư thay thế
    trong "Gợi ý cấp liệu" phải hiện theo ĐÚNG thứ tự lô được dùng trước (lô cũ nhất/FEFO trước),
    KHÔNG theo thứ tự khai báo mã trong nhóm (trước đây luôn lặp theo match_codes cố định — gây
    hiểu lầm khi lô CŨ của 1 mã thành viên lại hiện SAU lô MỚI của mã thành viên khác). Cũng xác
    nhận mỗi lô (pick/alternative) có kèm "received_at" để biết ngày nhập.

    Dùng 1 nhóm/vật tư RIÊNG (không tái dùng fixture `group` dùng chung cả file) để không bị lẫn
    tồn kho còn sót lại từ các test trước — expiry là tiêu chí FEFO chính, nếu lẫn lô cũ của test
    khác thì không kiểm soát được thứ tự thật."""
    mid1, code1 = _new_material(client, admin_h, "ORD1")
    mid2, code2 = _new_material(client, admin_h, "ORD2")
    g = client.post("/api/material-alt-groups", headers=admin_h, json={
        "code": "AG-GROUP-ORDER01", "name": "Malt test thứ tự FEFO", "member_material_ids": [mid1, mid2],
        "unit": "kg", "selection_mode": "single"})
    assert g.status_code == 201, g.text

    same_expiry = (utcnow() + timedelta(days=30)).isoformat()
    # code2 (mid2): lô CŨ hơn, tồn ít — sẽ được dùng HẾT trước trong hàng đợi FEFO chung.
    r_old = client.post("/api/warehouse/receive", headers=admin_h, json={
        "material_id": mid2, "quantity": 4, "uom": "kg", "location": "Kho phân xưởng",
        "expiry": same_expiry, "received_at": (utcnow() - timedelta(days=10)).isoformat()})
    assert r_old.status_code == 200, r_old.text
    lot_old = r_old.json()["lot_id"]
    # code1 (mid1): lô MỚI hơn, tồn nhiều — chỉ được dùng tới SAU khi lô cũ ở trên đã hết.
    r_new = client.post("/api/warehouse/receive", headers=admin_h, json={
        "material_id": mid1, "quantity": 50, "uom": "kg", "location": "Kho phân xưởng",
        "expiry": same_expiry, "received_at": (utcnow() - timedelta(days=2)).isoformat()})
    assert r_new.status_code == 200, r_new.text
    lot_new = r_new.json()["lot_id"]

    version_id = _recipe_version_group(client, admin_h, "ORDER01", "AG-GROUP-ORDER01", qty=10)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="ORDER01")

    sug = client.get(f"/api/dispense/{batch_id}/suggest", headers=admin_h).json()
    assert len(sug["lines"]) == 2
    # Dòng ĐẦU phải là mã của lô CŨ hơn (code2, được dùng/pick trước), không phải theo thứ tự
    # khai báo mã (code1 < code2) như trước đây.
    assert sug["lines"][0]["material_code"] == code2
    assert sug["lines"][1]["material_code"] == code1
    assert sug["lines"][0]["picks"] == [{
        "lot_id": lot_old, "lot_code": sug["lines"][0]["picks"][0]["lot_code"], "quantity": 4.0,
        "uom": "kg", "expiry": sug["lines"][0]["picks"][0]["expiry"],
        "received_at": sug["lines"][0]["picks"][0]["received_at"]}]
    assert sug["lines"][1]["picks"][0]["lot_id"] == lot_new
    assert sug["lines"][1]["picks"][0]["quantity"] == 6.0

    # "received_at" phải có mặt và đúng ngày nhập thật của từng lô (để FE hiện "nhập ngày...").
    got_old = datetime.fromisoformat(sug["lines"][0]["picks"][0]["received_at"].replace("Z", "+00:00"))
    got_new = datetime.fromisoformat(sug["lines"][1]["picks"][0]["received_at"].replace("Z", "+00:00"))
    assert got_old < got_new
    alt_old = next(a for a in sug["lines"][0]["alternatives"] if a["lot_id"] == lot_old)
    assert alt_old["received_at"] is not None
