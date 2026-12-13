"""Test Lô thành phẩm (Mẻ SX) nhập kho thành phẩm (WMS, hệ pallet/case) — thay thế vai trò của
routers/brewing.py::approve_bottle (module Nấu-Lọc-Chiết cũ, đã THÁO khỏi WMS, xem docstring
hiện tại của approve_bottle).

MỖI DÒNG phân bổ (quy cách đóng gói) có nút "Duyệt nhập kho TP" RIÊNG (yêu cầu người dùng
2026-09-20: "Mỗi quy cách sẽ có 1 nút duyệt nhập kho TP") — 2 hành động tách biệt:
- save_pack_lot_allocations (PUT .../pack-allocations, quyền batch.execute) — nhân viên chiết
  khai/lưu phân bổ NGAY trong lúc chiết, không chờ Duyệt KCS. Lưu lại saved_by/saved_at cho
  TỪNG dòng.
- release_pack_lot_allocation (POST .../pack-allocations/{row_id}/release, quyền
  production.release_to_wms) — Giám đốc/Phó GĐ SX duyệt nhập kho CHO ĐÚNG 1 dòng, vẫn phải chờ
  đã Duyệt KCS (p.approved). Lưu lại released_by/released_at cho dòng đó, tạo đúng số Pallet
  thật theo quy cách (case_count = units_per_pallet, + 1 pallet lẻ nếu còn dư). Dòng đã release
  là bất biến — không sửa/xóa được nữa.
`unstocked_remainder` (BatchPackLot property) = SL theo ca - tổng SL các dòng ĐÃ release — dùng
để cảnh báo "còn vỉ/két chưa được duyệt nhập kho thành phẩm".
Xem services/wms.py::_build_pallet.
"""

import os
import tempfile

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest
from fastapi.testclient import TestClient

from app.database import engine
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
def kcs_h(client):
    return _login(client, "kcs", "123456")


@pytest.fixture(scope="module")
def kcs_truongphong_h(client):
    return _login(client, "kcs_truongphong", "123456")


def _make_batch(client, admin_h, batch_code):
    rid = client.get("/api/recipes", headers=admin_h).json()[0]["recipe_id"]
    vers = client.get(f"/api/recipes/{rid}/versions", headers=admin_h).json()
    v = next(v for v in vers if v["state"] == "effective")
    oid = client.get("/api/brewing/orders", headers=admin_h).json()[0]["brew_order_id"]
    b = client.post("/api/batches", headers=admin_h,
                    json={"order_id": oid, "recipe_version_id": v["version_id"],
                          "batch_code": batch_code, "planned_qty": 1000, "allow_shortage": True})
    assert b.status_code == 201, b.text
    return b.json()["batch_id"]


def _make_bbt_line(client, admin_h, suffix):
    r = client.post("/api/lines", headers=admin_h,
                    json={"code": f"BBT-{suffix}", "name": f"Tank thành phẩm {suffix}", "kind": "tank_bbt"})
    assert r.status_code == 201, r.text
    return r.json()["code"]


def _run_batch_to_completed(client, admin_h, batch_id, actual_qty=None):
    for target in ("ready", "running"):
        r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": target})
        assert r.status_code == 200, r.text
    if actual_qty is None:
        actual_qty = client.get(f"/api/batches/{batch_id}", headers=admin_h).json()["planned_qty"]
    aq = client.post(f"/api/batches/{batch_id}/actual-qty", headers=admin_h, json={"actual_qty": actual_qty})
    assert aq.status_code == 200, aq.text
    fin = client.post(f"/api/batches/{batch_id}/finish", headers=admin_h, json={})
    assert fin.status_code == 200, fin.text
    r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "completed"})
    assert r.status_code == 200, r.text
    return r.json()


def _finish_source(client, admin_h, source, dich_nha_hl, nuoc_bai_khi_hl=0):
    """1 mẻ lọc tự có sẵn 1 khoản rút (draw) cho MỖI nguồn ngay lúc tạo lô lọc — "Kết thúc" tức
    là kết thúc mẻ đó, khai V dịch nha cho khoản rút của nguồn này. `source` là dict trả về từ
    GET .../sources (cần cả filter_lot_id lẫn link_id)."""
    batches = client.get(f"/api/batch-filter-lots/{source['filter_lot_id']}/batches", headers=admin_h).json()
    batch_link_id = batches[-1]["batch_link_id"]
    return client.put(f"/api/batch-filter-lots/batches/{batch_link_id}/finish", headers=admin_h,
                      json={"draws": [{"source_link_id": source["link_id"], "dich_nha_hl": dich_nha_hl}],
                           "nuoc_bai_khi_hl": nuoc_bai_khi_hl})


def _make_sku(client, admin_h, suffix, unit_type="vi", pack_size=24):
    fp = client.post("/api/finished-products", headers=admin_h,
                     json={"name": f"SKU test {suffix}", "code": f"SKU-{suffix}",
                          "uom": "lon", "unit_type": unit_type, "pack_size": pack_size})
    assert fp.status_code == 201, fp.text
    return fp.json()["finished_product_id"]


def _make_spec(client, admin_h, fp_id, code, units_per_pallet, layers=None):
    r = client.post("/api/packing-specs", headers=admin_h,
                    json={"code": code, "name": code, "finished_product_id": fp_id,
                         "units_per_pallet": units_per_pallet, "layers": layers})
    assert r.status_code == 201, r.text
    return r.json()["spec_id"]


def _save_allocations(client, headers, pack_lot_id, allocations):
    return client.put(f"/api/batch-pack-lots/{pack_lot_id}/pack-allocations", headers=headers,
                      json={"allocations": allocations})


def _make_location(client, admin_h, suffix, capacity=50):
    r = client.post("/api/wms/locations", headers=admin_h,
                    json={"code": f"LOC-{suffix}", "name": f"Vị trí {suffix}", "capacity": capacity})
    assert r.status_code == 201, r.text
    return r.json()["loc_id"]


def _release_row(client, headers, pack_lot_id, row_id, loc_id):
    return client.post(f"/api/batch-pack-lots/{pack_lot_id}/pack-allocations/{row_id}/release",
                       headers=headers, json={"loc_id": loc_id})


def _row_id_for_spec(pack_lot, spec_id):
    return next(r["row_id"] for r in pack_lot["pack_allocations"] if r["spec_id"] == spec_id)


def _make_group_with_param(client, admin_h, suffix):
    p = client.post("/api/qc/parameters", headers=admin_h,
                    json={"code": f"CT_{suffix}", "name": f"Chỉ tiêu {suffix}", "lsl": 1, "usl": 10})
    assert p.status_code == 201, p.text
    param_id = p.json()["param_id"]
    g = client.post("/api/qc/groups", headers=admin_h,
                    json={"code": f"GRP_{suffix}", "name": f"Nhóm {suffix}"})
    assert g.status_code == 201, g.text
    group_id = g.json()["group_id"]
    it = client.post(f"/api/qc/groups/{group_id}/items", headers=admin_h,
                     json={"param_id": param_id, "mandatory": True})
    assert it.status_code == 201, it.text
    return group_id, f"CT_{suffix}"


def _build_pack_lot(client, admin_h, suffix, fp_id, ca1=10, ca2=0, ca3=0, v_drawn=900, approve=True):
    """mẻ nấu -> tank -> lô lọc duyệt KCS -> lô thành phẩm + khai SL theo ca, SẴN SÀNG để lưu
    phân bổ/nhập kho. `approve=True` cũng Duyệt KCS lô TP luôn. Trả về pack_lot_id."""
    batch_id = _make_batch(client, admin_h, None)
    _run_batch_to_completed(client, admin_h, batch_id)
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch_id], "tank_code": f"TANK-PKWMS-{suffix}"})
    assert tank.status_code == 201, tank.text
    to_bbt = _make_bbt_line(client, admin_h, suffix)
    draw = client.post("/api/batch-filter-lots", headers=admin_h, json={
        "filter_lot_code": f"FLOT-PKWMS-{suffix}", "to_bbt": to_bbt,
        "sources": [{"source_type": "tank", "source_tank_id": tank.json()["tank_id"]}],
        "category": "Bia lon",
    })
    assert draw.status_code == 201, draw.text
    filter_lot_id = draw.json()["filter_lot_id"]
    src = client.get(f"/api/batch-filter-lots/{filter_lot_id}/sources", headers=admin_h).json()[0]
    fin = _finish_source(client, admin_h, src, v_drawn)
    assert fin.status_code == 200, fin.text
    appr = client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=admin_h)
    assert appr.status_code == 200, appr.text

    pack = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 1000, "pack_lot_code": f"PKG-PKWMS-{suffix}",
        "lot_no": f"LOT-PKWMS-{suffix}", "finished_product_id": fp_id, "line": "CL01",
    })
    assert pack.status_code == 201, pack.text
    pack_lot_id = pack.json()["pack_lot_id"]

    shifts = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h,
                        json={"ca1_qty": ca1, "ca2_qty": ca2, "ca3_qty": ca3})
    assert shifts.status_code == 200, shifts.text

    if approve:
        approve_r = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=admin_h)
        assert approve_r.status_code == 200, approve_r.text
    return pack_lot_id


def test_release_row_creates_full_and_remainder_pallets_and_stamps_who(client, admin_h):
    """110 vỉ/pallet, khai 250 vỉ trong 1 dòng -> 2 pallet đầy (110) + 1 pallet lẻ (30). Lưu lại
    đúng saved_by lúc lưu và released_by lúc duyệt nhập kho cho dòng đó."""
    fp_id = _make_sku(client, admin_h, "ROW01")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 110, layers=10)
    pack_lot_id = _build_pack_lot(client, admin_h, "ROW01", fp_id, ca1=250)

    loc_id = _make_location(client, admin_h, "ROW01")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 250}])
    assert saved.status_code == 200, saved.text
    row = saved.json()["pack_allocations"][0]
    assert row["saved_by"] == "admin" and row["released"] is False
    assert saved.json()["unstocked_remainder"] == 250

    release = _release_row(client, admin_h, pack_lot_id, row["row_id"], loc_id)
    assert release.status_code == 200, release.text
    result = release.json()
    assert len(result["pallet_codes"]) == 3
    assert result["stocked"] is True
    assert result["location"] == "LOC-ROW01"

    p = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    released_row = p["pack_allocations"][0]
    assert released_row["released"] is True and released_row["released_by"] == "admin"
    assert released_row["location"] == "LOC-ROW01"
    assert p["stocked"] is True and p["stocked_by"] == "admin"
    assert p["unstocked_remainder"] == 0

    pallets = client.get("/api/wms/pallets", headers=admin_h).json()
    made = [pl for pl in pallets if pl["pallet_code"] in result["pallet_codes"]]
    case_counts = sorted(pl["case_count"] for pl in made)
    assert case_counts == [30, 110, 110]
    for pl in made:
        assert pl["units_per_case"] == 24
        assert pl["status"] == "stored"
        assert pl["location"] == "LOC-ROW01"


def test_delete_pack_lot_blocked_once_stocked_even_with_reason(client, admin_h):
    """Yêu cầu người dùng 2026-10-13: "lô chiết đã nhập kho thành phẩm thì không được xóa" —
    chặn CỨNG kể cả có lý do (khác hẳn chặn `approved` một mình, có thể bypass bằng lý do, xem
    test_batch_pipeline_audit_fixes.py) vì đã tạo Pallet THẬT trong kho — xóa sẽ để Pallet mồ
    côi, lệch tồn kho thật."""
    fp_id = _make_sku(client, admin_h, "DELSTOCK01")
    spec_id = _make_spec(client, admin_h, fp_id, "QC-DELSTOCK01", 50)
    pack_lot_id = _build_pack_lot(client, admin_h, "DELSTOCK01", fp_id, ca1=50)
    loc_id = _make_location(client, admin_h, "DELSTOCK01")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 50}])
    assert saved.status_code == 200, saved.text
    row = saved.json()["pack_allocations"][0]
    release = _release_row(client, admin_h, pack_lot_id, row["row_id"], loc_id)
    assert release.status_code == 200, release.text

    blocked = client.delete(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h,
                            params={"reason": "Thu xoa du co ly do"})
    assert blocked.status_code == 409, blocked.text
    assert "nhập kho" in blocked.json()["detail"]


def test_delete_pack_lot_blocked_when_partially_released_not_fully_stocked(client, admin_h):
    """`stocked` chỉ True khi HẾT quy cách đã release — nhưng 1 dòng released đã tạo Pallet thật,
    nên vẫn phải chặn xóa dù pack lot CHƯA fully stocked."""
    fp_id = _make_sku(client, admin_h, "DELPARTIAL01", unit_type="keg", pack_size=1)
    spec_a = _make_spec(client, admin_h, fp_id, "QC-A-DELPARTIAL01", 100)
    spec_b = _make_spec(client, admin_h, fp_id, "QC-B-DELPARTIAL01", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "DELPARTIAL01", fp_id, ca1=100, ca2=110)
    loc_id = _make_location(client, admin_h, "DELPARTIAL01")
    saved = _save_allocations(client, admin_h, pack_lot_id,
                              [{"spec_id": spec_a, "quantity": 100}, {"spec_id": spec_b, "quantity": 110}])
    assert saved.status_code == 200, saved.text
    row_a = _row_id_for_spec(saved.json(), spec_a)
    release_a = _release_row(client, admin_h, pack_lot_id, row_a, loc_id)
    assert release_a.status_code == 200, release_a.text
    p = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    assert p["stocked"] is False   # còn dòng B chưa release

    blocked = client.delete(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h,
                            params={"reason": "Thu xoa du co ly do"})
    assert blocked.status_code == 409, blocked.text


def test_update_pack_lot_qty_blocked_once_stocked(client, admin_h):
    """Yêu cầu người dùng 2026-10-13: đã nhập kho thì không cho sửa "Số lượng cấp chiết" nữa —
    Pallet thật đã tạo theo SL cũ, sửa sau đó sẽ hoàn/trừ sai on_hand lô lọc nguồn, lệch hẳn với
    tồn kho WMS thật (mirror chặn xóa ở test_delete_pack_lot_blocked_once_stocked_even_with_reason)."""
    fp_id = _make_sku(client, admin_h, "QTYSTOCK01")
    spec_id = _make_spec(client, admin_h, fp_id, "QC-QTYSTOCK01", 50)
    pack_lot_id = _build_pack_lot(client, admin_h, "QTYSTOCK01", fp_id, ca1=50)
    loc_id = _make_location(client, admin_h, "QTYSTOCK01")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 50}])
    assert saved.status_code == 200, saved.text
    row = saved.json()["pack_allocations"][0]
    release = _release_row(client, admin_h, pack_lot_id, row["row_id"], loc_id)
    assert release.status_code == 200, release.text

    blocked = client.put(f"/api/batch-pack-lots/{pack_lot_id}/qty", headers=admin_h, json={"qty": 500})
    assert blocked.status_code == 409, blocked.text
    assert "nhập kho" in blocked.json()["detail"]


def test_update_pack_lot_shifts_blocked_once_stocked(client, admin_h):
    """Mirror test_update_pack_lot_qty_blocked_once_stocked — đã nhập kho thì không cho sửa SL
    chiết theo ca nữa (tránh unstocked_remainder lệch thành số âm vô nghĩa)."""
    fp_id = _make_sku(client, admin_h, "SHIFTSTOCK01")
    spec_id = _make_spec(client, admin_h, fp_id, "QC-SHIFTSTOCK01", 50)
    pack_lot_id = _build_pack_lot(client, admin_h, "SHIFTSTOCK01", fp_id, ca1=50)
    loc_id = _make_location(client, admin_h, "SHIFTSTOCK01")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 50}])
    assert saved.status_code == 200, saved.text
    row = saved.json()["pack_allocations"][0]
    release = _release_row(client, admin_h, pack_lot_id, row["row_id"], loc_id)
    assert release.status_code == 200, release.text

    blocked = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h,
                         json={"ca1_qty": 30})
    assert blocked.status_code == 409, blocked.text
    assert "nhập kho" in blocked.json()["detail"]


def test_each_row_has_independent_release_button_and_remainder_warning(client, admin_h):
    """2 dòng (2 quy cách khác nhau) — duyệt nhập kho từng dòng RIÊNG, cảnh báo còn thiếu giảm
    dần đúng theo từng lần duyệt (yêu cầu người dùng 2026-09-20)."""
    fp_id = _make_sku(client, admin_h, "ROW02", unit_type="keg", pack_size=1)
    spec_a = _make_spec(client, admin_h, fp_id, "QC-A", 100)
    spec_b = _make_spec(client, admin_h, fp_id, "QC-B", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "ROW02", fp_id, ca1=100, ca2=110)

    loc_id = _make_location(client, admin_h, "ROW02")
    saved = _save_allocations(client, admin_h, pack_lot_id,
                              [{"spec_id": spec_a, "quantity": 100}, {"spec_id": spec_b, "quantity": 110}])
    assert saved.status_code == 200, saved.text
    row_a = _row_id_for_spec(saved.json(), spec_a)
    row_b = _row_id_for_spec(saved.json(), spec_b)
    assert saved.json()["unstocked_remainder"] == 210

    release_a = _release_row(client, admin_h, pack_lot_id, row_a, loc_id)
    assert release_a.status_code == 200, release_a.text
    assert release_a.json()["stocked"] is False   # còn dòng B chưa duyệt

    mid = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    assert mid["unstocked_remainder"] == 110
    assert mid["stocked"] is False

    release_b = _release_row(client, admin_h, pack_lot_id, row_b, loc_id)
    assert release_b.status_code == 200, release_b.text
    assert release_b.json()["stocked"] is True

    done = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    assert done["unstocked_remainder"] == 0
    assert done["stocked"] is True

    pallets = client.get("/api/wms/pallets", headers=admin_h).json()
    codes = release_a.json()["pallet_codes"] + release_b.json()["pallet_codes"]
    made = [pl for pl in pallets if pl["pallet_code"] in codes]
    assert sorted(pl["case_count"] for pl in made) == [100, 110]


def test_pallets_endpoint_filters_by_lot_code(client, admin_h):
    """`GET /wms/pallets?lot_code=...` (thêm 2026-09-25 cho trang chi tiết Lô thành phẩm — tóm tắt
    "đã đóng bao nhiêu pallet theo từng số vỉ") CHỈ trả đúng pallet của lô đó, không lẫn pallet
    của lô KHÁC (khác lot_no) dù cùng SKU/cùng thời điểm."""
    fp_id = _make_sku(client, admin_h, "LOTFILTER", unit_type="keg", pack_size=1)
    spec_a = _make_spec(client, admin_h, fp_id, "QC-A", 100)
    spec_b = _make_spec(client, admin_h, fp_id, "QC-B", 110)
    loc_id = _make_location(client, admin_h, "LOTFILTER")

    pack_lot_1 = _build_pack_lot(client, admin_h, "LOTFILTER1", fp_id, ca1=100)
    saved1 = _save_allocations(client, admin_h, pack_lot_1, [{"spec_id": spec_a, "quantity": 100}])
    row1 = saved1.json()["pack_allocations"][0]["row_id"]
    rel1 = _release_row(client, admin_h, pack_lot_1, row1, loc_id)
    assert rel1.status_code == 200, rel1.text

    pack_lot_2 = _build_pack_lot(client, admin_h, "LOTFILTER2", fp_id, ca1=110)
    saved2 = _save_allocations(client, admin_h, pack_lot_2, [{"spec_id": spec_b, "quantity": 110}])
    row2 = saved2.json()["pack_allocations"][0]["row_id"]
    rel2 = _release_row(client, admin_h, pack_lot_2, row2, loc_id)
    assert rel2.status_code == 200, rel2.text

    p1 = client.get(f"/api/batch-pack-lots/{pack_lot_1}", headers=admin_h).json()
    lot_code_1 = p1["lot_no"] or p1["pack_lot_code"]

    filtered = client.get("/api/wms/pallets", headers=admin_h, params={"lot_code": lot_code_1}).json()
    assert filtered, filtered
    assert all(pl["lot_code"] == lot_code_1 for pl in filtered)
    codes_1 = set(rel1.json()["pallet_codes"])
    codes_2 = set(rel2.json()["pallet_codes"])
    returned_codes = {pl["pallet_code"] for pl in filtered}
    assert returned_codes == codes_1
    assert not (returned_codes & codes_2)


def test_release_row_blocked_until_kcs_approved(client, admin_h):
    fp_id = _make_sku(client, admin_h, "NOAPPROVE")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "NOAPPROVE", fp_id, ca1=110, approve=False)

    loc_id = _make_location(client, admin_h, "NOAPPROVE")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 110}])
    assert saved.status_code == 200, saved.text
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    blocked = _release_row(client, admin_h, pack_lot_id, row_id, loc_id)
    assert blocked.status_code == 409, blocked.text
    assert "Duyệt KCS" in blocked.json()["detail"]

    approve = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=admin_h)
    assert approve.status_code == 200, approve.text

    release = _release_row(client, admin_h, pack_lot_id, row_id, loc_id)
    assert release.status_code == 200, release.text


def test_release_row_blocked_when_already_released(client, admin_h):
    fp_id = _make_sku(client, admin_h, "DUPROW")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "DUPROW", fp_id, ca1=110)
    loc_id = _make_location(client, admin_h, "DUPROW")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 110}])
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    ok = _release_row(client, admin_h, pack_lot_id, row_id, loc_id)
    assert ok.status_code == 200, ok.text

    dup = _release_row(client, admin_h, pack_lot_id, row_id, loc_id)
    assert dup.status_code == 409, dup.text


@pytest.mark.skipif(
    engine.dialect.name == "sqlite",
    reason=(
        "SQLite không hỗ trợ khoá hàng thật qua with_for_update()/table hint (chỉ MSSQL/"
        "Postgres có) nên race KHÔNG BỊ CHẶN ngay cả sau khi sửa (đã xác nhận: test fail cả "
        "trước lẫn sau khi thêm lock_for_update trên SQLite) — đây CHÍNH LÀ lý do SQLite không "
        "tái hiện được lỗi gốc đã gây sự cố production. Chạy với "
        "MES_TEST_DATABASE_URL trỏ SQL Server/Postgres thật để kiểm chứng bản vá này."
    ),
)
def test_release_row_concurrent_double_submit_creates_pallets_only_once(client, admin_h):
    """Sự cố production 2026-12-12: 2 request release gần như đồng thời cùng 1 dòng (người dùng
    bấm lại khi request trước đang chậm) cả 2 đều qua được check "released" rồi MỖI request tạo
    1 bộ pallet riêng — lô có 109 pallet thay vì 55 (PKG-540765, dòng c82754e0, release cách
    nhau 15 giây, cùng 1 người, cả 2 lần đều trả 200). Nguyên nhân: with_for_update() một mình
    KHÔNG khoá gì trên SQL Server, xem common.py::lock_for_update. Test gọi THẬT 2 thread riêng
    (2 session DB riêng, như 2 request thật qua TestClient) cùng release 1 dòng — SQLite không
    tái hiện y hệt đặc tính khoá MSSQL, nhưng bất biến NGHIỆP VỤ phải đúng trên MỌI dialect:
    đúng 1 lần thành công, số pallet tạo ra = ceil(qty/units_per_pallet), KHÔNG được gấp đôi."""
    import math
    import threading

    fp_id = _make_sku(client, admin_h, "RACE01")
    spec_id = _make_spec(client, admin_h, fp_id, "QCRACE", 100)
    pack_lot_id = _build_pack_lot(client, admin_h, "RACE01", fp_id, ca1=540)
    loc_id = _make_location(client, admin_h, "RACE01", capacity=50)
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 540}])
    assert saved.status_code == 200, saved.text
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    results = []
    barrier = threading.Barrier(2)

    def fire():
        barrier.wait()   # 2 thread cùng xuất phát gần như đồng thời, mô phỏng đúng kịch bản
                          # "bấm lại khi request trước đang chậm" đã gây sự cố
        r = _release_row(client, admin_h, pack_lot_id, row_id, loc_id)
        results.append(r)

    threads = [threading.Thread(target=fire) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive(), "1 trong 2 request release bị treo quá 15s"

    assert len(results) == 2
    oks = [r for r in results if r.status_code == 200]
    rejected = [r for r in results if r.status_code != 200]
    assert len(oks) == 1, (
        f"Phải đúng 1 trong 2 request release đồng thời thành công, thực tế mã trả về: "
        f"{[r.status_code for r in results]}")
    assert rejected[0].status_code == 409, rejected[0].text
    assert "đã được Duyệt nhập kho" in rejected[0].json()["detail"]

    p = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    lot_code = p["lot_no"] or p["pack_lot_code"]
    pallets = client.get("/api/wms/pallets", headers=admin_h, params={"lot_code": lot_code}).json()
    expected_pallets = math.ceil(540 / 100)
    assert len(pallets) == expected_pallets, (
        f"Kỳ vọng đúng {expected_pallets} pallet (ceil(540/100)), thực tế {len(pallets)} — nhiều "
        "hơn tức đã tạo pallet trùng do thiếu khoá hàng thật (đúng lỗi gây sự cố 2026-12-12)")


def test_release_row_large_batch_5400_units_54_pallets_succeeds(client, admin_h):
    """Release 1 dòng lớn (5.400 đơn vị, upc=100 -> 54 pallet full, giống quy mô gây sự cố
    production 2026-12-12) vẫn phải thành công trọn vẹn, đúng số pallet, sau khi đổi sang bulk
    insert wms_case + gộp audit 1 dòng/lần release (xem wms.py::_build_pallet,
    batch_pipeline.py::release_pack_lot_allocation). Đo trên SQLite local (không có độ trễ
    mạng/khoá CSDL như MSSQL thật): 0.51s (code cũ, 1 INSERT/thùng + 1 audit/pallet) -> 0.23s
    (đã sửa) cho cùng 1 lần release — xem commit message Việc 3 để biết số đo đầy đủ."""
    fp_id = _make_sku(client, admin_h, "BIGREL540")
    spec_id = _make_spec(client, admin_h, fp_id, "QCBIGREL", 100)
    pack_lot_id = _build_pack_lot(client, admin_h, "BIGREL540", fp_id, ca1=5400)
    loc_id = _make_location(client, admin_h, "BIGREL540", capacity=60)
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 5400}])
    assert saved.status_code == 200, saved.text
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    r = _release_row(client, admin_h, pack_lot_id, row_id, loc_id)
    assert r.status_code == 200, r.text
    assert len(r.json()["pallet_codes"]) == 54

    p = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    assert p["pack_allocations"][0]["released"] is True
    assert p["stocked"] is True


def test_release_row_not_found(client, admin_h):
    fp_id = _make_sku(client, admin_h, "NOROW")
    loc_id = _make_location(client, admin_h, "NOROW")
    pack_lot_id = _build_pack_lot(client, admin_h, "NOROW", fp_id, ca1=110)
    missing = _release_row(client, admin_h, pack_lot_id, "not-a-real-row-id", loc_id)
    assert missing.status_code == 404, missing.text


def test_release_row_requires_loc_id(client, admin_h):
    fp_id = _make_sku(client, admin_h, "NOLOC")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "NOLOC", fp_id, ca1=110)
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 110}])
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    missing_loc = client.post(f"/api/batch-pack-lots/{pack_lot_id}/pack-allocations/{row_id}/release",
                              headers=admin_h, json={"loc_id": ""})
    assert missing_loc.status_code == 409, missing_loc.text
    assert "vị trí kho" in missing_loc.json()["detail"]

    bad_loc = _release_row(client, admin_h, pack_lot_id, row_id, "not-a-real-loc-id")
    assert bad_loc.status_code == 404, bad_loc.text


def test_release_row_blocked_when_location_full(client, admin_h):
    fp_id = _make_sku(client, admin_h, "LOCFULL")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 100)
    loc_id = _make_location(client, admin_h, "LOCFULL", capacity=1)
    pack_lot_id = _build_pack_lot(client, admin_h, "LOCFULL", fp_id, ca1=150)
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 150}])
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    # 150 vỉ / 100 mỗi pallet -> 2 pallet (1 đầy + 1 lẻ), vị trí chỉ chứa được 1 -> chặn, không
    # tạo pallet nào cả (kiểm tra trước, xuất sau).
    blocked = _release_row(client, admin_h, pack_lot_id, row_id, loc_id)
    assert blocked.status_code == 409, blocked.text
    assert "không đủ chỗ" in blocked.json()["detail"]

    p = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    assert p["pack_allocations"][0]["released"] is False


def test_release_row_blocked_when_pallet_count_absurdly_high(client, admin_h):
    """Nhập nhầm số lượng (vd. dư số 0) có thể sinh ra hàng nghìn pallet trong 1 lần duyệt —
    mỗi pallet là 1 db.commit() riêng nên số lượng lớn khiến request treo/timeout, trả về lỗi
    500 khó hiểu thay vì thông báo rõ ràng (lỗi thật gặp khi test 2026-09-20: duyệt 1 dòng
    300.000 vỉ / 100 vỉ mỗi pallet = 3000 pallet). Chặn sớm, không tạo pallet nào."""
    fp_id = _make_sku(client, admin_h, "HUGEQTY")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 1)
    loc_id = _make_location(client, admin_h, "HUGEQTY", capacity=10000)
    pack_lot_id = _build_pack_lot(client, admin_h, "HUGEQTY", fp_id, ca1=501)
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 501}])
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    blocked = _release_row(client, admin_h, pack_lot_id, row_id, loc_id)
    assert blocked.status_code == 409, blocked.text
    assert "vượt quá" in blocked.json()["detail"]

    p = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    assert p["pack_allocations"][0]["released"] is False
    pallets = client.get("/api/wms/pallets", headers=admin_h).json()
    assert not any(pl["lot_code"] == p["lot_no"] for pl in pallets)


def test_save_cannot_modify_or_drop_released_row(client, admin_h):
    """Dòng đã Duyệt nhập kho (đã tạo pallet thật) là bất biến — không cho đổi spec/số lượng,
    và nếu client gửi thiếu dòng đó thì tự khôi phục lại nguyên trạng (không mất vết pallet)."""
    fp_id = _make_sku(client, admin_h, "IMMUT")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 110)
    spec_other = _make_spec(client, admin_h, fp_id, "QC02", 50)
    pack_lot_id = _build_pack_lot(client, admin_h, "IMMUT", fp_id, ca1=110)
    loc_id = _make_location(client, admin_h, "IMMUT")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 110}])
    row_id = saved.json()["pack_allocations"][0]["row_id"]
    _release_row(client, admin_h, pack_lot_id, row_id, loc_id)

    tampered = _save_allocations(client, admin_h, pack_lot_id,
                                 [{"row_id": row_id, "spec_id": spec_id, "quantity": 999}])
    assert tampered.status_code == 409, tampered.text
    assert "không thể sửa" in tampered.json()["detail"]

    # Gửi thiếu dòng đã released (client cũ) — server tự khôi phục lại, không mất.
    dropped = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_other, "quantity": 5}])
    assert dropped.status_code == 200, dropped.text
    rows = dropped.json()["pack_allocations"]
    assert any(r["row_id"] == row_id and r["released"] for r in rows)
    assert any(r["spec_id"] == spec_other for r in rows)


def test_release_row_blocked_when_spec_belongs_to_other_sku(client, admin_h):
    """Chặn ngay lúc LƯU (spec sai SKU không thể lưu được) — xác nhận vẫn giữ nguyên hành vi cũ."""
    fp_a = _make_sku(client, admin_h, "SKUA")
    fp_b = _make_sku(client, admin_h, "SKUB")
    spec_b = _make_spec(client, admin_h, fp_b, "QC-B", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "SKUA", fp_a, ca1=110)

    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_b, "quantity": 110}])
    assert saved.status_code == 409, saved.text
    assert "không thuộc SKU" in saved.json()["detail"]


def test_save_allocations_requires_batch_execute_permission(client, admin_h, kcs_h):
    """kcs chỉ có quyền quality.release, không có batch.execute (chỉ nhân viên vận hành/kỹ
    thuật mới khai được phân bổ đóng gói — mirror update_pack_lot_shifts)."""
    fp_id = _make_sku(client, admin_h, "PERMSAVE")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "PERMSAVE", fp_id, ca1=110)

    forbidden = _save_allocations(client, kcs_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 110}])
    assert forbidden.status_code == 403, forbidden.text


def test_release_row_requires_production_release_to_wms_permission(client, admin_h, kcs_h):
    """kcs KHÔNG có production.release_to_wms (KCS chỉ duyệt chất lượng — quyền nhập kho là việc
    khác) — vanhanh giờ CÓ quyền này (xem test_release_row_allowed_for_vanhanh bên dưới, yêu cầu
    người dùng 2026-09-26: "vận hành được quyền nhập, khi KCS đã duyệt")."""
    fp_id = _make_sku(client, admin_h, "PERM01")
    spec_id = _make_spec(client, admin_h, fp_id, "QC01", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "PERM01", fp_id, ca1=5)
    loc_id = _make_location(client, admin_h, "PERM01")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 5}])
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    forbidden = _release_row(client, kcs_h, pack_lot_id, row_id, loc_id)
    assert forbidden.status_code == 403, forbidden.text


def test_release_row_allowed_for_vanhanh(client, admin_h, vanhanh_h):
    """Vận hành được nhập kho thành phẩm SAU KHI KCS đã duyệt (p.approved) — release_pack_lot_
    allocation vẫn tự chặn nếu chưa Duyệt KCS, quyền production.release_to_wms chỉ quyết định AI
    được bấm nút, không bỏ qua chốt chất lượng (yêu cầu người dùng 2026-09-26)."""
    fp_id = _make_sku(client, admin_h, "PERM02")
    spec_id = _make_spec(client, admin_h, fp_id, "QC02", 110)
    pack_lot_id = _build_pack_lot(client, admin_h, "PERM02", fp_id, ca1=5)
    loc_id = _make_location(client, admin_h, "PERM02")
    saved = _save_allocations(client, admin_h, pack_lot_id, [{"spec_id": spec_id, "quantity": 5}])
    row_id = saved.json()["pack_allocations"][0]["row_id"]

    ok = _release_row(client, vanhanh_h, pack_lot_id, row_id, loc_id)
    assert ok.status_code == 200, ok.text
    assert ok.json()["pallet_codes"]


def test_pack_lot_warns_then_allows_duplicate_lot_no_with_confirm(client, admin_h):
    """Số lô bia (lot_no) KHÔNG còn bị chặn cứng khi trùng (đổi 2026-10-01, yêu cầu người dùng:
    "cho phép nhập 2 lô giống nhau và hỏi bạn có muốn nhập 2 lô giống nhau không") — thiếu
    confirm_duplicate_lot_no thì vẫn báo lỗi (409) để CẢNH BÁO, nhưng gửi kèm confirm_duplicate_
    lot_no=True thì PHẢI tạo được, kể cả trùng y hệt số lô bia của lô khác (trước 2026-10-01 đây
    là UniqueConstraint DB thật, chặn tuyệt đối không có đường vòng — yêu cầu người dùng
    2026-09-01)."""
    fp_id = _make_sku(client, admin_h, "DUPLOT")
    pack_lot_id = _build_pack_lot(client, admin_h, "DUPLOT1", fp_id, ca1=5)
    dup_lot_no = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()["lot_no"]

    batch_id = _make_batch(client, admin_h, None)
    _run_batch_to_completed(client, admin_h, batch_id)
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch_id], "tank_code": "TANK-PKWMS-DUPLOT2"})
    to_bbt = _make_bbt_line(client, admin_h, "DUPLOT2")
    draw = client.post("/api/batch-filter-lots", headers=admin_h, json={
        "filter_lot_code": "FLOT-PKWMS-DUPLOT2", "to_bbt": to_bbt,
        "sources": [{"source_type": "tank", "source_tank_id": tank.json()["tank_id"]}],
        "category": "Bia lon",
    })
    filter_lot_id = draw.json()["filter_lot_id"]
    src = client.get(f"/api/batch-filter-lots/{filter_lot_id}/sources", headers=admin_h).json()[0]
    _finish_source(client, admin_h, src, 900)
    client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=admin_h)

    dup = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 500, "pack_lot_code": "PKG-PKWMS-DUPLOT2", "lot_no": dup_lot_no,
        "finished_product_id": fp_id, "line": "CL01"})
    assert dup.status_code == 409, dup.text
    assert "Bạn có chắc vẫn muốn dùng lại" in dup.json()["detail"]

    # Xác nhận lại (confirm_duplicate_lot_no=True) -> PHẢI tạo được, dù trùng y hệt số lô bia.
    confirmed = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 500, "pack_lot_code": "PKG-PKWMS-DUPLOT2B", "lot_no": dup_lot_no,
        "finished_product_id": fp_id, "line": "CL01", "confirm_duplicate_lot_no": True})
    assert confirmed.status_code == 201, confirmed.text
    assert confirmed.json()["lot_no"] == dup_lot_no

    # Lần thứ 3: số lô bia giờ đã có 2 lô TP -> vẫn phải CẢNH BÁO (409) + cho tạo khi xác nhận,
    # KHÔNG được 500 MultipleResultsFound (prod 2026-12-13, số lô 1913).
    third = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 500, "pack_lot_code": "PKG-PKWMS-DUPLOT2C", "lot_no": dup_lot_no,
        "finished_product_id": fp_id, "line": "CL01"})
    assert third.status_code == 409, third.text
    third_ok = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 500, "pack_lot_code": "PKG-PKWMS-DUPLOT2C", "lot_no": dup_lot_no,
        "finished_product_id": fp_id, "line": "CL01", "confirm_duplicate_lot_no": True})
    assert third_ok.status_code == 201, third_ok.text

    ok = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 500, "pack_lot_code": "PKG-PKWMS-DUPLOT3", "lot_no": dup_lot_no + "-B",
        "finished_product_id": fp_id, "line": "CL01"})
    assert ok.status_code == 201, ok.text


def test_approve_pack_lot_with_fail_requires_kcs_truongphong(client, admin_h, kcs_h, kcs_truongphong_h):
    """Lỗi #3 (ultrareview 2026-12): approve_pack_lot trước đây cho duyệt bất kể còn chỉ tiêu FAIL
    hay không — rủi ro an toàn thực phẩm. Yêu cầu người dùng: lô CÓ chỉ tiêu FAIL chỉ Trưởng
    phòng KCS (quyền quality.capa_approve_kcs) mới được duyệt; nhân viên KCS thường (chỉ có
    quality.release) bị chặn 403."""
    fp_id = _make_sku(client, admin_h, "APPRFAIL01")
    pack_lot_id = _build_pack_lot(client, admin_h, "APPRFAIL01", fp_id, ca1=50, approve=False)

    group_id, code = _make_group_with_param(client, admin_h, "APPRFAIL01")
    link = client.post("/api/qc/stage-groups", headers=admin_h,
                       json={"stage": "thanh_pham", "group_id": group_id, "mandatory": True})
    assert link.status_code == 201, link.text
    try:
        rec = client.post("/api/brewing/qc-results", headers=admin_h,
                          json={"stage": "thanh_pham", "scope_type": "batch_pack_lot", "scope_id": pack_lot_id,
                                "parameter": code, "value": 99, "lower_limit": 1, "upper_limit": 10})
        assert rec.status_code == 201, rec.text

        forbidden = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=kcs_h)
        assert forbidden.status_code == 403, forbidden.text

        # Còn FAIL -> bắt buộc có lý do, kể cả Trưởng phòng KCS (yêu cầu người dùng 2026-12-08:
        # "cần phải trưởng phòng KCS duyệt, thì bổ sung thêm lý do bắt buộc").
        no_reason = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=kcs_truongphong_h,
                                json={})
        assert no_reason.status_code in (400, 409), no_reason.text
        assert "lý do duyệt" in no_reason.json()["detail"]

        ok = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=kcs_truongphong_h,
                         json={"reason": "Đã đánh giá rủi ro, cho phép xuất xưởng có kiểm soát"})
        assert ok.status_code == 200, ok.text
        assert ok.json()["approved"] is True
        assert ok.json()["qc_has_fail"] is True
    finally:
        client.delete(f"/api/qc/stage-groups/{link.json()['link_id']}", headers=admin_h)


def test_approve_pack_lot_without_fail_allows_plain_kcs(client, admin_h, kcs_h):
    """Lô KHÔNG có chỉ tiêu FAIL/deviation mở — nhân viên KCS thường (quality.release) vẫn duyệt
    bình thường, không bị đòi thêm quyền Trưởng phòng KCS (mirror hành vi trước khi vá lỗi #3)."""
    fp_id = _make_sku(client, admin_h, "APPROK01")
    pack_lot_id = _build_pack_lot(client, admin_h, "APPROK01", fp_id, ca1=50, approve=False)

    ok = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=kcs_h)
    assert ok.status_code == 200, ok.text
    assert ok.json()["approved"] is True
    assert ok.json()["qc_has_fail"] is False


def test_approve_filter_lot_with_fail_requires_kcs_truongphong(client, admin_h, kcs_h, kcs_truongphong_h):
    """Lô lọc còn chỉ tiêu FAIL cũng phải qua đúng chốt chặn như lô thành phẩm (yêu cầu người
    dùng 2026-12-09: "Lọc nếu có chỉ tiêu fail thì cũng cần phải trưởng phòng KCS duyệt, và cũng
    phải đưa ra lý do") — mirror test_approve_pack_lot_with_fail_requires_kcs_truongphong."""
    batch_id = _make_batch(client, admin_h, None)
    _run_batch_to_completed(client, admin_h, batch_id)
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch_id], "tank_code": "TANK-APPRFLFAIL01"})
    assert tank.status_code == 201, tank.text
    to_bbt = _make_bbt_line(client, admin_h, "APPRFLFAIL01")

    group_id, code = _make_group_with_param(client, admin_h, "APPRFLFAIL01")
    link = client.post("/api/qc/stage-groups", headers=admin_h,
                       json={"stage": "loc", "group_id": group_id, "mandatory": True})
    assert link.status_code == 201, link.text
    try:
        draw = client.post("/api/batch-filter-lots", headers=admin_h, json={
            "filter_lot_code": "FLOT-APPRFLFAIL01", "to_bbt": to_bbt,
            "sources": [{"source_type": "tank", "source_tank_id": tank.json()["tank_id"]}],
            "category": "Bia lon",
        })
        assert draw.status_code == 201, draw.text
        filter_lot_id = draw.json()["filter_lot_id"]
        src = client.get(f"/api/batch-filter-lots/{filter_lot_id}/sources", headers=admin_h).json()[0]
        fin = _finish_source(client, admin_h, src, 900)
        assert fin.status_code == 200, fin.text

        rec = client.post("/api/brewing/qc-results", headers=admin_h,
                          json={"stage": "loc", "scope_type": "batch_filter_lot", "scope_id": filter_lot_id,
                                "parameter": code, "value": 99, "lower_limit": 1, "upper_limit": 10})
        assert rec.status_code == 201, rec.text

        forbidden = client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=kcs_h)
        assert forbidden.status_code == 403, forbidden.text

        no_reason = client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=kcs_truongphong_h,
                                json={})
        assert no_reason.status_code in (400, 409), no_reason.text
        assert "lý do duyệt" in no_reason.json()["detail"]

        ok = client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=kcs_truongphong_h,
                         json={"reason": "Đã đánh giá rủi ro, cho phép lọc tiếp có kiểm soát"})
        assert ok.status_code == 200, ok.text
        assert ok.json()["qc_approved"] is True
        assert ok.json()["qc_has_fail"] is True

        audit = client.get("/api/audit", headers=admin_h,
                           params={"entity_id": filter_lot_id, "action": "approve"})
        assert audit.status_code == 200, audit.text
        assert audit.json()[0]["reason"] == "Đã đánh giá rủi ro, cho phép lọc tiếp có kiểm soát"
    finally:
        client.delete(f"/api/qc/stage-groups/{link.json()['link_id']}", headers=admin_h)


def test_approve_filter_lot_blocked_when_category_scoped_param_missing(client, admin_h):
    """Lỗi #8 (ultrareview 2026-12): approve_filter_lot quên truyền category=fl.category cho
    stage_qc_status, khiến required_params_for_stage tự coi như category=None, LOẠI HẲN nhóm chỉ
    tiêu gán riêng cho Loại sản phẩm (CATEGORY_SCOPED_STAGES gồm "loc") — KCS ký duyệt được dù
    chưa khai đủ chỉ tiêu bắt buộc riêng cho category đó, rủi ro an toàn thực phẩm. Lô lọc gán
    category="Bia lon", nhóm chỉ tiêu gán RIÊNG cho category="Bia lon" (không phải nhóm chung)
    -> phải bị chặn khi chưa khai, phải qua được khi đã khai đủ."""
    batch_id = _make_batch(client, admin_h, None)
    _run_batch_to_completed(client, admin_h, batch_id)
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch_id], "tank_code": "TANK-APPRCAT01"})
    assert tank.status_code == 201, tank.text
    to_bbt = _make_bbt_line(client, admin_h, "APPRCAT01")

    group_id, code = _make_group_with_param(client, admin_h, "APPRCAT01")
    link = client.post("/api/qc/stage-groups", headers=admin_h,
                       json={"stage": "loc", "group_id": group_id, "mandatory": True, "category": "Bia lon"})
    assert link.status_code == 201, link.text
    try:
        draw = client.post("/api/batch-filter-lots", headers=admin_h, json={
            "filter_lot_code": "FLOT-APPRCAT01", "to_bbt": to_bbt,
            "sources": [{"source_type": "tank", "source_tank_id": tank.json()["tank_id"]}],
            "category": "Bia lon",
        })
        assert draw.status_code == 201, draw.text
        filter_lot_id = draw.json()["filter_lot_id"]
        src = client.get(f"/api/batch-filter-lots/{filter_lot_id}/sources", headers=admin_h).json()[0]
        fin = _finish_source(client, admin_h, src, 900)
        assert fin.status_code == 200, fin.text

        blocked = client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=admin_h)
        assert blocked.status_code >= 400, blocked.text
        assert code in blocked.json()["detail"], (
            "Phải báo thiếu đúng chỉ tiêu gán riêng theo category — nếu qua được thì bug chưa "
            f"sửa (category bị bỏ qua): {blocked.json()['detail']!r}")

        rec = client.post("/api/brewing/qc-results", headers=admin_h,
                          json={"stage": "loc", "scope_type": "batch_filter_lot", "scope_id": filter_lot_id,
                                "parameter": code, "value": 5, "lower_limit": 1, "upper_limit": 10})
        assert rec.status_code == 201, rec.text

        ok = client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=admin_h)
        assert ok.status_code == 200, ok.text
        assert ok.json()["qc_approved"] is True
    finally:
        client.delete(f"/api/qc/stage-groups/{link.json()['link_id']}", headers=admin_h)


def test_approve_pack_lot_blocked_when_category_scoped_param_missing(client, admin_h):
    """Lỗi #8 (ultrareview 2026-12) — mirror test trên cho stage "thanh_pham"/approve_pack_lot.
    BatchPackLot không tự lưu category, phải kế thừa từ lô lọc nguồn (fl.category) — approve_
    pack_lot quên truyền category= nên cũng bỏ qua nhóm chỉ tiêu gán riêng theo Loại sản phẩm."""
    fp_id = _make_sku(client, admin_h, "APPRCATPK01")
    pack_lot_id = _build_pack_lot(client, admin_h, "APPRCATPK01", fp_id, ca1=50, approve=False)

    group_id, code = _make_group_with_param(client, admin_h, "APPRCATPK01")
    link = client.post("/api/qc/stage-groups", headers=admin_h,
                       json={"stage": "thanh_pham", "group_id": group_id, "mandatory": True,
                            "category": "Bia lon"})
    assert link.status_code == 201, link.text
    try:
        blocked = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=admin_h)
        assert blocked.status_code >= 400, blocked.text
        assert code in blocked.json()["detail"], (
            "Phải báo thiếu đúng chỉ tiêu gán riêng theo category — nếu qua được thì bug chưa "
            f"sửa (category bị bỏ qua): {blocked.json()['detail']!r}")

        rec = client.post("/api/brewing/qc-results", headers=admin_h,
                          json={"stage": "thanh_pham", "scope_type": "batch_pack_lot", "scope_id": pack_lot_id,
                                "parameter": code, "value": 5, "lower_limit": 1, "upper_limit": 10})
        assert rec.status_code == 201, rec.text

        ok = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=admin_h)
        assert ok.status_code == 200, ok.text
        assert ok.json()["approved"] is True
    finally:
        client.delete(f"/api/qc/stage-groups/{link.json()['link_id']}", headers=admin_h)
