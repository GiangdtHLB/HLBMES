"""Test "Sửa Thực tế" (adjust_actual) trên bảng Định mức↔Thực tế của "Cấp liệu cho mẻ" — tự
tính chênh lệch với thực tế hiện tại rồi tự cấp thêm (tăng, qua FEFO all-or-nothing) hoặc hoàn
lại (giảm, theo LIFO — hoàn lô đã dùng GẦN NHẤT trước). Xem services/dispense.py::adjust_actual.
"""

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
    """DB tạm dùng chung cả file (module-scope) — nhiều test trong file này CỐ Ý để mẻ dở dang
    (kịch bản cấp liệu THẤT BẠI/chỉ 1 phần) không transition tiếp. Điều kiện cấp liệu mở rộng
    2026-09-16 (services/dispense.py::_assert_dispensable) giờ chặn theo CẢ planned/ready/
    running/held (không chỉ running/held như trước) — mẻ dở dang của test TRƯỚC sẽ chặn oan mẻ
    của test SAU nếu không dọn. Hủy MỌI mẻ còn ở trạng thái chưa chốt (không đụng completed/
    closed — không phát sinh ở các test file cấp liệu này) SAU KHI mỗi test chạy xong (teardown,
    không phải trước) để không ảnh hưởng các test tự tạo NHIỀU mẻ cùng lúc trong chính nó."""
    yield
    batches = client.get("/api/batches", headers=admin_h).json()
    for b in batches:
        if b["state"] in ("planned", "ready", "running", "held"):
            client.post(f"/api/batches/{b['batch_id']}/transition", headers=admin_h,
                        json={"target": "cancelled"})


def _clear_seed_batch_9002(client, admin_h):
    """seed.py cố tình để mẻ demo "9002" ở trạng thái "running, chưa cấp liệu lần nào" (demo màn
    Cấp liệu) — với điều kiện cấp liệu mới (2026-09-15, _assert_dispensable), MỌI mẻ mà file test
    này tạo ra SAU 9002 (cùng DB tạm) sẽ bị chặn cấp liệu vì "còn mẻ bắt đầu trước chưa cấp liệu".
    File này không test tính năng xếp hàng đó — hủy 9002 trước khi tạo mẻ test để không bị chặn
    oan (idempotent — gọi lại nhiều lần vô hại). Gọi trực tiếp trong _new_batch (không dùng
    fixture riêng) để tránh phụ thuộc thứ tự khởi tạo fixture cùng scope với _seeded."""
    batches = client.get("/api/batches", headers=admin_h).json()
    b9002 = next((b for b in batches if b.get("batch_code") == "9002"), None)
    if b9002 and b9002["state"] in ("running", "held"):
        r = client.post(f"/api/batches/{b9002['batch_id']}/transition", headers=admin_h,
                        json={"target": "cancelled"})
        assert r.status_code == 200, r.text


def _new_material(client, admin_h, suffix):
    r = client.post("/api/materials", headers=admin_h,
                    json={"code": f"ADJ-{suffix}", "name": f"Vật tư test {suffix}", "uom": "kg"})
    assert r.status_code == 201, r.text
    return r.json()["material_id"], r.json()["code"]


def _receive_workshop_lot(client, admin_h, material_id, qty, days_to_expiry):
    r = client.post("/api/warehouse/receive", headers=admin_h, json={
        "material_id": material_id, "quantity": qty, "uom": "kg",
        "location": "Kho phân xưởng",
        "expiry": (utcnow() + timedelta(days=days_to_expiry)).isoformat(),
    })
    assert r.status_code == 200, r.text
    return r.json()["lot_id"]


def _recipe_version(client, admin_h, suffix, material_code, qty, base_qty=100):
    bt = client.post("/api/beer-types", headers=admin_h,
                     json={"code": f"BT-ADJ-{suffix}", "name": f"Loại test {suffix}"})
    assert bt.status_code == 201, bt.text
    r = client.post("/api/recipes", headers=admin_h,
                    json={"code": f"CT-ADJ-{suffix}", "name": "Test recipe sửa thực tế",
                         "beer_type_id": bt.json()["beer_type_id"]})
    assert r.status_code == 201, r.text
    recipe_id = r.json()["recipe_id"]
    prod = client.post("/api/products", headers=admin_h,
                       json={"code": f"PRD-ADJ-{suffix}", "name": f"Dịch test {suffix}", "uom": "L",
                            "beer_type_id": bt.json()["beer_type_id"]})
    assert prod.status_code == 201, prod.text
    v = client.post(f"/api/recipes/{recipe_id}/versions", headers=admin_h,
                    json={"base_qty": base_qty, "base_uom": "L", "product_id": prod.json()["product_id"],
                         "materials": [{"material_code": material_code, "qty": qty, "uom": "kg"}]})
    assert v.status_code == 201, v.text
    version_id = v.json()["version_id"]
    for target in ("review", "approved", "effective"):
        t = client.post(f"/api/recipes/versions/{version_id}/transition", headers=admin_h,
                        json={"target": target})
        assert t.status_code == 200, t.text
    return version_id


def _new_batch(client, admin_h, version_id, planned_qty, suffix, allow_shortage=False):
    _clear_seed_batch_9002(client, admin_h)
    oid = client.get("/api/brewing/orders", headers=admin_h).json()[0]["brew_order_id"]
    b = client.post("/api/batches", headers=admin_h,
                    json={"order_id": oid, "recipe_version_id": version_id,
                         "planned_qty": planned_qty,   # batch_code: để tự sinh (giờ bắt buộc số nguyên)
                         "allow_shortage": allow_shortage})
    assert b.status_code == 201, b.text
    batch_id = b.json()["batch_id"]
    # Điều kiện cấp liệu mới (yêu cầu người dùng 2026-09-15, services/dispense.py::
    # _assert_dispensable) chặn cấp liệu khi mẻ chưa có start_at — mọi mẻ test trong file này đều
    # cần cấp liệu nên set sẵn ngay sau khi tạo.
    s = client.post(f"/api/batches/{batch_id}/start", headers=admin_h,
                    json={"start_at": utcnow().isoformat()})
    assert s.status_code == 200, s.text
    return batch_id


def _bom_actual(client, admin_h, batch_id, code):
    bom = client.get(f"/api/batches/{batch_id}/bom", headers=admin_h).json()
    return next(l for l in bom["lines"] if l["material_code"] == code)["actual"]


def test_adjust_increase_uses_fefo_and_blocked_without_reason(client, admin_h):
    material_id, code = _new_material(client, admin_h, "INC01")
    lot_id = _receive_workshop_lot(client, admin_h, material_id, 50, days_to_expiry=10)
    version_id = _recipe_version(client, admin_h, "INC01", code, qty=100, base_qty=100)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="INC01", allow_shortage=True)

    no_reason = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h,
                            json={"material_code": code, "new_actual": 20, "reason": ""})
    assert no_reason.status_code == 409, no_reason.text   # lý do rỗng -> chặn

    adj = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h,
                      json={"material_code": code, "new_actual": 20, "reason": "Cân lại thấy cần thêm 20kg"})
    assert adj.status_code == 200, adj.text
    assert _bom_actual(client, admin_h, batch_id, code) == 20.0

    lot_after = next(l for l in client.get("/api/lots", headers=admin_h).json() if l["lot_id"] == lot_id)
    assert lot_after["quantity"] == 30.0   # 50 - 20

    hist = client.get(f"/api/dispense?batch_id={batch_id}", headers=admin_h).json()
    adj_disp = next(d for d in hist if d["mode"] == "adjust")
    assert adj_disp["lines"][0]["quantity"] == 20.0 and adj_disp["lines"][0]["reason"]


def test_adjust_increase_blocked_all_or_nothing_when_insufficient(client, admin_h):
    material_id, code = _new_material(client, admin_h, "INCSHORT01")
    lot_id = _receive_workshop_lot(client, admin_h, material_id, 5, days_to_expiry=10)
    version_id = _recipe_version(client, admin_h, "INCSHORT01", code, qty=100, base_qty=100)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="INCSHORT01", allow_shortage=True)

    blocked = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h,
                          json={"material_code": code, "new_actual": 20, "reason": "cần thêm"})
    assert blocked.status_code == 409, blocked.text

    lot_after = next(l for l in client.get("/api/lots", headers=admin_h).json() if l["lot_id"] == lot_id)
    assert lot_after["quantity"] == 5.0   # chưa trừ gì


def test_adjust_decrease_refunds_most_recently_used_lot_first(client, admin_h):
    material_id, code = _new_material(client, admin_h, "DEC01")
    lot_old = _receive_workshop_lot(client, admin_h, material_id, 10, days_to_expiry=5)    # dùng trước (FEFO)
    lot_new = _receive_workshop_lot(client, admin_h, material_id, 10, days_to_expiry=30)   # dùng sau
    version_id = _recipe_version(client, admin_h, "DEC01", code, qty=100, base_qty=100)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="DEC01", allow_shortage=True)

    # Cấp 2 lần liên tiếp -> lô cũ (FEFO) dùng trước hết 10, rồi lô mới dùng 5 -> thực tế = 15.
    first = client.post(f"/api/dispense/{batch_id}", headers=admin_h,
                        json={"lines": [{"material_code": code, "quantity": 10}]})
    assert first.status_code == 200, first.text
    second = client.post(f"/api/dispense/{batch_id}", headers=admin_h,
                         json={"lines": [{"material_code": code, "quantity": 5}]})
    assert second.status_code == 200, second.text
    assert _bom_actual(client, admin_h, batch_id, code) == 15.0

    # Sửa Thực tế xuống 12 -> hoàn 3kg -> phải hoàn về lot_new (lần dùng GẦN NHẤT) trước, không
    # đụng tới lot_old dù lot_old là lô FEFO/lô dùng đầu tiên.
    adj = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h,
                      json={"material_code": code, "new_actual": 12, "reason": "Cân lại thấy dùng ít hơn"})
    assert adj.status_code == 200, adj.text
    assert _bom_actual(client, admin_h, batch_id, code) == 12.0

    lots = {l["lot_id"]: l["quantity"] for l in client.get("/api/lots", headers=admin_h).json()}
    assert lots[lot_old] == 0.0     # vẫn hết (không hoàn)
    assert lots[lot_new] == 8.0     # 10 - 5 dùng + 3 hoàn = 8


def test_adjust_decrease_blocked_when_more_than_consumed_history(client, admin_h):
    material_id, code = _new_material(client, admin_h, "DECGUARD01")
    _receive_workshop_lot(client, admin_h, material_id, 10, days_to_expiry=10)
    version_id = _recipe_version(client, admin_h, "DECGUARD01", code, qty=100, base_qty=100)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="DECGUARD01", allow_shortage=True)
    disp = client.post(f"/api/dispense/{batch_id}", headers=admin_h,
                       json={"lines": [{"material_code": code, "quantity": 4}]})
    assert disp.status_code == 200, disp.text

    over = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h,
                       json={"material_code": code, "new_actual": -1, "reason": "test âm"})
    assert over.status_code == 409, over.text   # muốn hoàn 5kg nhưng chỉ có 4kg lịch sử để hoàn


def test_adjust_decrease_blocked_when_own_output_consumed_downstream(client, admin_h):
    """Mirror đúng chặn của delete_batch — nếu lô mà mẻ này SẢN XUẤT RA đã bị mẻ khác dùng tiếp,
    không thể giảm "Thực tế" (hoàn lại NVL đã dùng) nữa, dù EBR chưa khóa (yêu cầu người dùng
    2026-09-21: "đã dùng rồi thì không thể sửa")."""
    material_id, code = _new_material(client, admin_h, "DECOUT01")
    _receive_workshop_lot(client, admin_h, material_id, 10, days_to_expiry=10)
    version_id = _recipe_version(client, admin_h, "DECOUT01", code, qty=100, base_qty=100)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="DECOUT01", allow_shortage=True)
    disp = client.post(f"/api/dispense/{batch_id}", headers=admin_h,
                       json={"lines": [{"material_code": code, "quantity": 4}]})
    assert disp.status_code == 200, disp.text

    produce = client.post(f"/api/batches/{batch_id}/produce", headers=admin_h,
                          json={"lot_code": "LOT-DECOUT01-OUT", "quantity": 200, "lot_type": "brew"})
    assert produce.status_code == 201, produce.text
    out_lot_id = produce.json()["lot_id"]
    release = client.post("/api/quality/hold", headers=admin_h,
                          json={"scope_type": "lot", "scope_id": out_lot_id, "on_hold": False})
    assert release.status_code == 200, release.text

    batch2_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="DECOUT01-B2", allow_shortage=True)
    consume2 = client.post(f"/api/batches/{batch2_id}/consume", headers=admin_h,
                           json={"lot_id": out_lot_id, "quantity": 50})
    assert consume2.status_code == 200, consume2.text

    blocked = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h,
                          json={"material_code": code, "new_actual": 1, "reason": "test giảm sau khi output đã dùng"})
    assert blocked.status_code == 409, blocked.text


def test_adjust_decrease_allowed_when_lot_consumed_by_other_batch_since(client, admin_h):
    """ĐỔI 2026-12-16 (yêu cầu dev, mẻ 3040/CaCl2/lô 2026-00471 bị chặn oan phải sửa tay SQL):
    lô mà mẻ A đã lấy, SAU ĐÓ mẻ B lấy tiếp (kể cả rút về 0) — vẫn PHẢI hoàn lại được cho mẻ A.
    Hoàn lại chỉ cộng đúng phần A ghi thừa vào tồn hiện tại: lô 10, A ghi 4 (thật dùng 2), B lấy
    6 -> vật lý còn 2 = 0 + hoàn 2 -> không tồn ảo. Trước đây (2026-10-07) chặn 409."""
    material_id, code = _new_material(client, admin_h, "DECTOUCH01")
    lot_id = _receive_workshop_lot(client, admin_h, material_id, 10, days_to_expiry=10)
    version_id = _recipe_version(client, admin_h, "DECTOUCH01", code, qty=100, base_qty=100)
    batch_a = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="DECTOUCH01-A", allow_shortage=True)
    disp_a = client.post(f"/api/dispense/{batch_a}", headers=admin_h,
                        json={"lines": [{"material_code": code, "quantity": 4}]})
    assert disp_a.status_code == 200, disp_a.text

    batch_b = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="DECTOUCH01-B", allow_shortage=True)
    disp_b = client.post(f"/api/dispense/{batch_b}", headers=admin_h,
                        json={"lines": [{"material_code": code, "quantity": 6}]})
    assert disp_b.status_code == 200, disp_b.text   # mẻ B lấy nốt 6kg còn lại -> lô về 0

    lot_before = next(l for l in client.get("/api/lots", headers=admin_h).json() if l["lot_id"] == lot_id)
    assert lot_before["quantity"] == 0.0

    ok = client.post(f"/api/dispense/{batch_a}/adjust", headers=admin_h,
                     json={"material_code": code, "new_actual": 2, "reason": "cân lại thấy dùng ít hơn"})
    assert ok.status_code == 200, ok.text
    assert _bom_actual(client, admin_h, batch_a, code) == 2.0
    assert _bom_actual(client, admin_h, batch_b, code) == 6.0   # mẻ B không bị đụng
    lot_after = next(l for l in client.get("/api/lots", headers=admin_h).json() if l["lot_id"] == lot_id)
    assert lot_after["quantity"] == 2.0   # 10 - 4 - 6 + 2


def test_adjust_decrease_still_blocked_when_lot_transferred_out_since(client, admin_h):
    """Ngược lại: CẢ lô bị chuyển đi khỏi Kho phân xưởng sau khi mẻ tiêu thụ (lô giờ nằm ở kho
    khác, còn phần mẻ ghi thừa vật lý vẫn ở phân xưởng) thì VẪN chặn hoàn lại như cũ — chỉ nới cho
    trường hợp tiêu thụ tiếp (2026-12-16). (Chuyển 1 PHẦN thì tách sang lô mới, lô gốc vẫn ở phân
    xưởng nên hoàn lại vào lô gốc vẫn đúng — không chặn.)"""
    material_id, code = _new_material(client, admin_h, "DECXFER01")
    lot_id = _receive_workshop_lot(client, admin_h, material_id, 10, days_to_expiry=10)
    version_id = _recipe_version(client, admin_h, "DECXFER01", code, qty=100, base_qty=100)
    batch_a = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="DECXFER01-A", allow_shortage=True)
    disp_a = client.post(f"/api/dispense/{batch_a}", headers=admin_h,
                        json={"lines": [{"material_code": code, "quantity": 4}]})
    assert disp_a.status_code == 200, disp_a.text

    out = client.post("/api/warehouse/transfer", headers=admin_h,
                      json={"lot_id": lot_id, "quantity": 6, "location_to": "Kho công ty",
                            "reason": "tra het ve kho cong ty sau khi me da cap lieu"})
    assert out.status_code == 200, out.text

    blocked = client.post(f"/api/dispense/{batch_a}/adjust", headers=admin_h,
                          json={"material_code": code, "new_actual": 2, "reason": "cân lại thấy dùng ít hơn"})
    assert blocked.status_code == 409, blocked.text
    assert _bom_actual(client, admin_h, batch_a, code) == 4.0


def test_adjust_decrease_not_blocked_by_later_replenishment_transfer_in(client, admin_h):
    """Lô đã cấp cho mẻ, SAU ĐÓ được Kho công ty duyệt "Xuất theo đề nghị" chuyển THÊM hàng vào
    (merge, cùng lot_code, cùng lô phân xưởng) — đây CHỈ LÀ BỔ SUNG thêm tồn cho lô, không phải
    dùng tiếp/rút bớt, nên KHÔNG được chặn hoàn lại Thực tế (bug thực tế 2026-11-26, vật tư
    2NP124/lô 2026-00081 ở mẻ 3144: chặn oan "đã được dùng tiếp" dù lô chỉ tăng tồn)."""
    material_id, code = _new_material(client, admin_h, "REPLEN01")
    # Nhan 1 lo lon o Kho cong ty, chuyen 1 PHAN sang Kho phan xuong -> tao lo phan xuong voi
    # CUNG lot_code (xem warehouse.py::_transfer_lot nhanh "chua co dong nao -> tach dong moi,
    # dung lai cung lot_code").
    r = client.post("/api/warehouse/receive", headers=admin_h, json={
        "material_id": material_id, "quantity": 20, "uom": "kg", "location": "Kho công ty"})
    assert r.status_code == 200, r.text
    company_lot_id = r.json()["lot_id"]
    t1 = client.post("/api/warehouse/transfer", headers=admin_h,
                     json={"lot_id": company_lot_id, "quantity": 10, "location_to": "Kho phân xưởng",
                           "reason": "chuyen dot 1"})
    assert t1.status_code == 200, t1.text
    workshop_lot_id = t1.json()["lot_id"]

    version_id = _recipe_version(client, admin_h, "REPLEN01", code, qty=100, base_qty=100)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="REPLEN01", allow_shortage=True)
    disp = client.post(f"/api/dispense/{batch_id}", headers=admin_h,
                       json={"lines": [{"material_code": code, "quantity": 4}]})
    assert disp.status_code == 200, disp.text   # workshop_lot_id (10kg) la lo duy nhat -> tu dong duoc chon

    # SAU khi me da cap lieu -> Kho cong ty duyet THEM 1 dot chuyen nua vao CUNG lo phan xuong do
    # (merge, vi cung lot_code) -- chi tang ton, khong phai dung tiep.
    t2 = client.post("/api/warehouse/transfer", headers=admin_h,
                     json={"lot_id": company_lot_id, "quantity": 3, "location_to": "Kho phân xưởng",
                           "reason": "chuyen dot 2, sau khi me da cap lieu"})
    assert t2.status_code == 200, t2.text
    assert t2.json()["lot_id"] == workshop_lot_id   # merge vao dung lo cu, khong tao lo moi

    ok = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h,
                     json={"material_code": code, "new_actual": 1, "reason": "can lai thay dung it hon"})
    assert ok.status_code == 200, ok.text
    assert _bom_actual(client, admin_h, batch_id, code) == 1.0

    lot_after = next(l for l in client.get("/api/lots", headers=admin_h).json() if l["lot_id"] == workshop_lot_id)
    assert lot_after["quantity"] == 12.0   # 10 - 4 (cap lieu) + 3 (chuyen them) + 3 (hoan lai 4->1) = 12


def test_adjust_no_op_when_same_value_rejected(client, admin_h):
    material_id, code = _new_material(client, admin_h, "NOOP01")
    _receive_workshop_lot(client, admin_h, material_id, 10, days_to_expiry=10)
    version_id = _recipe_version(client, admin_h, "NOOP01", code, qty=100, base_qty=100)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="NOOP01", allow_shortage=True)
    client.post(f"/api/dispense/{batch_id}", headers=admin_h,
               json={"lines": [{"material_code": code, "quantity": 5}]})

    same = client.post(f"/api/dispense/{batch_id}/adjust", headers=admin_h,
                       json={"material_code": code, "new_actual": 5, "reason": "không đổi gì"})
    assert same.status_code == 409, same.text


def test_delete_batch_with_dispense_lines_succeeds(client, admin_h):
    """Lỗi prod 18/12 (nhà máy Hạ Long, NMHLMES): "Xóa mẻ" một mẻ ĐÃ cấp liệu -> 500
    "Internal Server Error" (UI báo 'Unexpected token I ... is not valid JSON'). SQL Server báo
    vỡ FK dispense_line.dispense_id -> dispense: services/batches.py::delete_batch db.delete()
    cả DispenseLine lẫn Dispense rồi flush 1 lần — 2 model không có relationship() nên unit of
    work không biết phải xóa con trước cha. SQLite (bộ test mặc định) không bật FK nên không lộ."""
    material_id, code = _new_material(client, admin_h, "DEL01")
    lot_id = _receive_workshop_lot(client, admin_h, material_id, 20, days_to_expiry=30)
    version_id = _recipe_version(client, admin_h, "DEL01", code, qty=10, base_qty=100)
    batch_id = _new_batch(client, admin_h, version_id, planned_qty=100, suffix="DEL01", allow_shortage=True)
    for q in (4, 3):
        d = client.post(f"/api/dispense/{batch_id}", headers=admin_h,
                        json={"lines": [{"material_code": code, "quantity": q}]})
        assert d.status_code == 200, d.text
    lot = next(l for l in client.get("/api/lots", headers=admin_h).json() if l["lot_id"] == lot_id)
    assert lot["quantity"] == 13

    r = client.delete(f"/api/batches/{batch_id}", headers=admin_h)
    assert r.status_code == 204, r.text
    assert client.get(f"/api/dispense?batch_id={batch_id}", headers=admin_h).json() == []
    lot = next(l for l in client.get("/api/lots", headers=admin_h).json() if l["lot_id"] == lot_id)
    assert lot["quantity"] == 20
