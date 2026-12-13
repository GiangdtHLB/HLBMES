"""Test 3 yêu cầu mới của người dùng (2026-08-31) cho pipeline "Mẻ sản xuất":

1. Lô thành phẩm (BatchPackLot) tạo theo kiểu "Chiết" — chọn Tank BBT nào đi chiết (mirror
   BottleRecord.from_bbt/add_bottle), server tự tìm lô lọc nguồn; kèm dây chuyền chiết + ngày
   giờ bắt đầu chiết (pack_date) + NVL cấp cho chiết (BatchPackLotMaterialUsage).
2. Tank lên men hiển thị ngày bắt đầu/kết thúc vào dịch + thời gian lên men thực tế so với
   chuẩn (Product.ferment_days_std) — xem services/batch_pipeline.py::_tank_out.

Xem services/batch_pipeline.py cho phần còn lại của pipeline (test_batch_pipeline.py/
test_batch_filter_order.py/test_batch_tank_gaps.py).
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


def _make_batch(client, admin_h, batch_code):
    rid = client.get("/api/recipes", headers=admin_h).json()[0]["recipe_id"]
    vers = client.get(f"/api/recipes/{rid}/versions", headers=admin_h).json()
    v = next(v for v in vers if v["state"] == "effective")
    oid = client.get("/api/brewing/orders", headers=admin_h).json()[0]["brew_order_id"]
    b = client.post("/api/batches", headers=admin_h,
                    json={"order_id": oid, "recipe_version_id": v["version_id"],
                          "batch_code": batch_code, "planned_qty": 1000, "allow_shortage": True})
    assert b.status_code == 201, b.text
    return b.json()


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


def _make_bbt_line(client, admin_h, suffix):
    r = client.post("/api/lines", headers=admin_h,
                    json={"code": f"BBT-{suffix}", "name": f"Tank thành phẩm {suffix}", "kind": "tank_bbt"})
    assert r.status_code == 201, r.text
    return r.json()["code"]


def _make_finished_product(client, admin_h, suffix):
    r = client.post("/api/finished-products", headers=admin_h,
                    json={"code": f"SKU-{suffix}", "name": f"SKU test {suffix}", "uom": "lon"})
    assert r.status_code == 201, r.text
    return r.json()["finished_product_id"]


def _lot_id_by_code(client, admin_h, lot_code):
    lots = client.get("/api/lots", headers=admin_h).json()
    return next(l for l in lots if l["lot_code"] == lot_code)


def _finish_source(client, admin_h, source, dich_nha_hl, nuoc_bai_khi_hl=0):
    """1 mẻ lọc tự có sẵn 1 khoản rút (draw) cho MỖI nguồn ngay lúc tạo lô lọc — "Kết thúc" tức
    là kết thúc mẻ đó, khai V dịch nha cho khoản rút của nguồn này. `source` là dict trả về từ
    GET .../sources (cần cả filter_lot_id lẫn link_id)."""
    batches = client.get(f"/api/batch-filter-lots/{source['filter_lot_id']}/batches", headers=admin_h).json()
    batch_link_id = batches[-1]["batch_link_id"]
    return client.put(f"/api/batch-filter-lots/batches/{batch_link_id}/finish", headers=admin_h,
                      json={"draws": [{"source_link_id": source["link_id"], "dich_nha_hl": dich_nha_hl}],
                           "nuoc_bai_khi_hl": nuoc_bai_khi_hl})


def _build_approved_filter_lot(client, admin_h, suffix, v_drawn=900):
    """mẻ nấu (chạy xong -> completed) -> tank -> lô lọc đã kết thúc + duyệt KCS. Trả về
    (batch, tank_id, filter_lot_id, to_bbt)."""
    batch = _make_batch(client, admin_h, None)   # batch_code giờ bắt buộc số nguyên — để tự sinh
    _run_batch_to_completed(client, admin_h, batch["batch_id"])
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch["batch_id"]], "tank_code": f"TANK-CHIET-{suffix}"})
    assert tank.status_code == 201, tank.text
    tank_id = tank.json()["tank_id"]
    to_bbt = _make_bbt_line(client, admin_h, suffix)
    draw = client.post("/api/batch-filter-lots", headers=admin_h, json={
        "filter_lot_code": f"FLOT-CHIET-{suffix}", "to_bbt": to_bbt,
        "sources": [{"source_type": "tank", "source_tank_id": tank_id}],
        "category": "Bia lon",
    })
    assert draw.status_code == 201, draw.text
    filter_lot_id = draw.json()["filter_lot_id"]
    src = client.get(f"/api/batch-filter-lots/{filter_lot_id}/sources", headers=admin_h).json()[0]
    fin = _finish_source(client, admin_h, src, v_drawn)
    assert fin.status_code == 200, fin.text
    appr = client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=admin_h)
    assert appr.status_code == 200, appr.text
    return batch, tank_id, filter_lot_id, to_bbt


def test_pack_lot_from_bbt_requires_eligible_tank(client, admin_h):
    unknown = client.post("/api/batch-pack-lots", headers=admin_h,
                          json={"from_bbt": "BBT-NOPE", "qty": 10, "pack_lot_code": "PKG-CHIET-BAD", "lot_no": "LOT-BAD"})
    assert unknown.status_code == 409, unknown.text  # not in eligible list -> DomainError

    missing = client.post("/api/batch-pack-lots", headers=admin_h,
                          json={"qty": 10, "pack_lot_code": "PKG-CHIET-BAD2"})
    assert missing.status_code == 422, missing.text  # from_bbt required by schema


def test_pack_lot_from_bbt_creates_with_line_and_pack_date(client, admin_h):
    _batch, _tank_id, filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "01")

    eligible = client.get("/api/batch-pack-lots/eligible-bbt-lines", headers=admin_h).json()
    row = next((r for r in eligible if r["code"] == to_bbt), None)
    assert row is not None, eligible
    assert row["on_hand_bbt"] == 900.0

    fp_id = _make_finished_product(client, admin_h, "CHIET01")
    # qty (Số lượng cấp chiết) đơn vị LÍT — 30000 lít = 300 hl, quy đổi khi trừ tồn lô lọc (hl).
    pack = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 30000, "pack_lot_code": "PKG-CHIET-01",
        "lot_no": "LOTBIA-01", "finished_product_id": fp_id, "line": "CL01",
        "pack_date": "2026-08-20T08:00:00",
    })
    assert pack.status_code == 201, pack.text
    p = pack.json()
    assert p["from_bbt"] == to_bbt
    assert p["filter_lot_id"] == filter_lot_id
    assert p["line"] == "CL01"
    assert p["pack_date"].startswith("2026-08-20T08:00:00")

    fl = client.get(f"/api/batch-filter-lots/{filter_lot_id}", headers=admin_h).json()
    assert fl["on_hand"] == 600.0  # 900 - 300 hl (qty 30000 lít), DELTA đúng như split_filter_lot_to_pack_lot

    # còn tồn (600 > 0) và vẫn đã duyệt hết -> vẫn đủ điều kiện chiết tiếp
    eligible2 = client.get("/api/batch-pack-lots/eligible-bbt-lines", headers=admin_h).json()
    row2 = next((r for r in eligible2 if r["code"] == to_bbt), None)
    assert row2 is not None and row2["on_hand_bbt"] == 600.0


def test_filter_lot_chiet_status_progresses_dang_chiet_1_phan_het(client, admin_h):
    """Yêu cầu người dùng 2026-09-25: "thêm cho tôi trạng thái chiết vào đây [màn Lô lọc], khi
    tạo lô chiết thì sẽ là đang chiết, khi chiết > 0 nhưng nhỏ hơn tổng hl, thì là chiết 1 phần,
    khi tồn là 0 thì là chiết hết" — đúng khuôn với _pack_lot_status (yêu cầu gốc 2026-09-02),
    chỉ khác là GỘP theo lô lọc (nhiều Lô TP con) thay vì tính riêng từng Lô TP."""
    _batch, _tank_id, filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "CHIETSTATUS", v_drawn=900)
    fp_id = _make_finished_product(client, admin_h, "CHIETSTATUS")

    # Chưa có Lô TP nào tách ra -> chưa có trạng thái chiết (None/rỗng), không hiện badge.
    fl0 = client.get(f"/api/batch-filter-lots/{filter_lot_id}", headers=admin_h).json()
    assert fl0["chiet_status"] is None
    assert fl0["chiet_status_label"] == ""

    # Tạo Lô TP đầu tiên (200 hl trong tổng 900hl) — CHƯA ghi ca nào -> "Đang chiết".
    pack1 = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 20000, "pack_lot_code": "PKG-CHIETSTATUS-1",
        "lot_no": "LOTBIA-CHIETSTATUS-1", "finished_product_id": fp_id, "line": "CL01",
    })
    assert pack1.status_code == 201, pack1.text
    pack_lot_id_1 = pack1.json()["pack_lot_id"]

    fl1 = client.get(f"/api/batch-filter-lots/{filter_lot_id}", headers=admin_h).json()
    assert fl1["on_hand"] == 700.0   # 900 - 200 hl (qty 20000 lít)
    assert fl1["chiet_status"] == "dang_chiet"
    assert fl1["chiet_status_label"] == "Đang chiết"

    # Ghi SL chiết ca 1 cho Lô TP đó (tổng 3 ca > 0) — tồn lô lọc (700hl) còn xa 0 -> "Chiết 1 phần".
    shift = client.put(f"/api/batch-pack-lots/{pack_lot_id_1}/shifts", headers=admin_h,
                       json={"ca1_qty": 5000, "ca1_end_at": "2026-09-25T08:00:00"})
    assert shift.status_code == 200, shift.text

    fl2 = client.get(f"/api/batch-filter-lots/{filter_lot_id}", headers=admin_h).json()
    assert fl2["chiet_status"] == "chiet_1_phan"
    assert fl2["chiet_status_label"] == "Chiết 1 phần"

    # Tạo Lô TP thứ 2 rút HẾT phần còn lại (700hl) -> tồn lô lọc về 0 -> "Chiết hết".
    pack2 = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 70000, "pack_lot_code": "PKG-CHIETSTATUS-2",
        "lot_no": "LOTBIA-CHIETSTATUS-2", "finished_product_id": fp_id, "line": "CL01",
    })
    assert pack2.status_code == 201, pack2.text

    fl3 = client.get(f"/api/batch-filter-lots/{filter_lot_id}", headers=admin_h).json()
    assert fl3["on_hand"] == 0.0
    assert fl3["chiet_status"] == "chiet_het"
    assert fl3["chiet_status_label"] == "Chiết hết"

    # Danh sách (list_filter_lots) phải cho ra CÙNG kết quả như get 1 lô (không lệch giữa 2 đường).
    listed = client.get("/api/batch-filter-lots", headers=admin_h).json()
    row = next(l for l in listed if l["filter_lot_id"] == filter_lot_id)
    assert row["chiet_status"] == "chiet_het"


def test_pack_lot_from_bbt_blocked_when_not_all_finished(client, admin_h):
    """1 tank thành phẩm cần NHIỀU mẻ lọc mới đầy — mẻ 1 đã kết thúc, mẻ 2 vừa mở CHƯA kết thúc
    -> tank BBT KHÔNG đủ điều kiện chiết (ended_at yêu cầu TẤT CẢ mẻ đã kết thúc) — approve cũng
    sẽ bị chặn."""
    b1 = _make_batch(client, admin_h, "1")
    _run_batch_to_completed(client, admin_h, b1["batch_id"])
    t1 = client.post("/api/batch-tanks", headers=admin_h,
                     json={"batch_ids": [b1["batch_id"]], "tank_code": "TANK-CHIETBLK-1"}).json()
    to_bbt = _make_bbt_line(client, admin_h, "BLK")
    draw = client.post("/api/batch-filter-lots", headers=admin_h, json={
        "filter_lot_code": "FLOT-CHIETBLK", "to_bbt": to_bbt,
        "sources": [{"source_type": "tank", "source_tank_id": t1["tank_id"]}],
        "category": "Bia lon",
    })
    assert draw.status_code == 201, draw.text
    filter_lot_id = draw.json()["filter_lot_id"]
    src = client.get(f"/api/batch-filter-lots/{filter_lot_id}/sources", headers=admin_h).json()[0]
    fin = _finish_source(client, admin_h, src, 500)
    assert fin.status_code == 200, fin.text

    added = client.post(f"/api/batch-filter-lots/{filter_lot_id}/batches", headers=admin_h)
    assert added.status_code == 201, added.text   # mẻ 2 mở, chưa kết thúc

    appr = client.post(f"/api/batch-filter-lots/{filter_lot_id}/approve", headers=admin_h)
    assert appr.status_code == 409, appr.text  # ended_at None (còn mẻ chưa kết thúc)

    eligible = client.get("/api/batch-pack-lots/eligible-bbt-lines", headers=admin_h).json()
    assert not any(r["code"] == to_bbt for r in eligible)

    bad = client.post("/api/batch-pack-lots", headers=admin_h,
                      json={"from_bbt": to_bbt, "qty": 100, "pack_lot_code": "PKG-CHIETBLK", "lot_no": "LOT-CHIETBLK"})
    assert bad.status_code == 409, bad.text


def test_pack_lot_material_usage_add_list_delete(client, admin_h):
    """Tên tự do đã bị bỏ (2026-09-16) — thêm NVL cho lô thành phẩm giờ LUÔN chọn theo vật tư
    (material_id), hệ thống tự chọn lô FIFO tại đúng "Ngày cấp" = ended_at, và bắt buộc lô đã có
    "Giờ kết thúc chiết" (ended_at) trước khi thêm được."""
    _batch, _tank_id, filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "MAT")
    fp_id = _make_finished_product(client, admin_h, "CHIETMAT")
    pack = client.post("/api/batch-pack-lots", headers=admin_h,
                       json={"from_bbt": to_bbt, "qty": 200, "pack_lot_code": "PKG-CHIET-MAT", "lot_no": "LOT-CHIET-MAT",
                             "finished_product_id": fp_id, "line": "CL01"})
    assert pack.status_code == 201, pack.text
    pack_lot_id = pack.json()["pack_lot_id"]

    empty = client.get(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h).json()
    assert empty == []

    mat = client.post("/api/materials", headers=admin_h,
                      json={"code": "MAT-CHIETCO2", "name": "CO2 thực phẩm", "uom": "kg"})
    assert mat.status_code == 201, mat.text
    material_id = mat.json()["material_id"]
    recv = client.post("/api/warehouse/receive", headers=admin_h,
                       json={"lot_code": "LOT-CHIETCO2-PX", "material_id": material_id,
                             "quantity": 20, "uom": "kg", "location": "Kho phân xưởng"})
    assert recv.status_code == 200, recv.text

    # Chưa có "Giờ kết thúc chiết" (ended_at) -> chưa thể thêm nguyên liệu.
    too_early = client.post(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h,
                            json={"material_id": material_id, "quantity": 5})
    assert too_early.status_code == 409, too_early.text

    upd = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h,
                     json={"ca1_qty": 200, "ca1_end_at": utcnow().isoformat()})
    assert upd.status_code == 200, upd.text

    add = client.post(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h,
                      json={"material_id": material_id, "quantity": 5})
    assert add.status_code == 201, add.text
    rows = add.json()
    assert len(rows) == 1
    usage_id = rows[0]["usage_id"]
    assert rows[0]["material_name"] == "CO2 thực phẩm"
    assert rows[0]["movement_id"]   # material_id-based -> luôn trừ kho thật qua lô FIFO

    no_material = client.post(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h,
                              json={"quantity": 1})
    assert no_material.status_code == 422, no_material.text   # material_id là field bắt buộc

    listed = client.get(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h).json()
    assert len(listed) == 1 and listed[0]["usage_id"] == usage_id

    delr = client.delete(f"/api/batch-pack-lots/materials/{usage_id}", headers=admin_h)
    assert delr.status_code == 204, delr.text


def test_update_pack_lot_material_qty_adjusts_stock_both_directions(client, admin_h):
    """Nút "Sửa" — đổi số lượng 1 dòng NVL đã dùng cho lô thành phẩm, giữ nguyên lô đã chọn, tồn
    kho phân xưởng điều chỉnh đúng theo chênh lệch cả khi tăng lẫn giảm (yêu cầu người dùng
    2026-10-06: "thêm nút sửa, cho sửa số lượng")."""
    _batch, _tank_id, filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "MATUPD")
    fp_id = _make_finished_product(client, admin_h, "CHIETMATUPD")
    pack = client.post("/api/batch-pack-lots", headers=admin_h,
                       json={"from_bbt": to_bbt, "qty": 200, "pack_lot_code": "PKG-CHIET-MATUPD", "lot_no": "LOT-CHIET-MATUPD",
                             "finished_product_id": fp_id, "line": "CL01"})
    assert pack.status_code == 201, pack.text
    pack_lot_id = pack.json()["pack_lot_id"]

    mat = client.post("/api/materials", headers=admin_h,
                      json={"code": "MAT-MATUPD", "name": "CO2 test sửa", "uom": "kg"})
    material_id = mat.json()["material_id"]
    recv = client.post("/api/warehouse/receive", headers=admin_h,
                       json={"lot_code": "LOT-MATUPD-PX", "material_id": material_id,
                             "quantity": 20, "uom": "kg", "location": "Kho phân xưởng"})
    assert recv.status_code == 200, recv.text
    upd = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h,
                     json={"ca1_qty": 200, "ca1_end_at": utcnow().isoformat()})
    assert upd.status_code == 200, upd.text
    add = client.post(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h,
                      json={"material_id": material_id, "quantity": 5})
    assert add.status_code == 201, add.text
    usage_id = add.json()[0]["usage_id"]
    assert _lot_id_by_code(client, admin_h, "LOT-MATUPD-PX")["quantity"] == 15

    inc = client.put(f"/api/batch-pack-lots/materials/{usage_id}", headers=admin_h, json={"quantity": 9})
    assert inc.status_code == 200, inc.text
    assert inc.json()["quantity"] == 9
    assert _lot_id_by_code(client, admin_h, "LOT-MATUPD-PX")["quantity"] == 11

    dec = client.put(f"/api/batch-pack-lots/materials/{usage_id}", headers=admin_h, json={"quantity": 2})
    assert dec.status_code == 200, dec.text
    assert dec.json()["quantity"] == 2
    assert _lot_id_by_code(client, admin_h, "LOT-MATUPD-PX")["quantity"] == 18


def test_update_pack_lot_material_qty_insufficient_stock_blocked(client, admin_h):
    _batch, _tank_id, filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "MATUPDSHORT")
    fp_id = _make_finished_product(client, admin_h, "CHIETMATUPDSHORT")
    pack = client.post("/api/batch-pack-lots", headers=admin_h,
                       json={"from_bbt": to_bbt, "qty": 200, "pack_lot_code": "PKG-CHIET-MATUPDSHORT",
                             "lot_no": "LOT-CHIET-MATUPDSHORT", "finished_product_id": fp_id, "line": "CL01"})
    assert pack.status_code == 201, pack.text
    pack_lot_id = pack.json()["pack_lot_id"]

    mat = client.post("/api/materials", headers=admin_h,
                      json={"code": "MAT-MATUPDSHORT", "name": "CO2 test sửa thiếu", "uom": "kg"})
    material_id = mat.json()["material_id"]
    recv = client.post("/api/warehouse/receive", headers=admin_h,
                       json={"lot_code": "LOT-MATUPDSHORT-PX", "material_id": material_id,
                             "quantity": 10, "uom": "kg", "location": "Kho phân xưởng"})
    assert recv.status_code == 200, recv.text
    upd = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h,
                     json={"ca1_qty": 200, "ca1_end_at": utcnow().isoformat()})
    assert upd.status_code == 200, upd.text
    add = client.post(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h,
                      json={"material_id": material_id, "quantity": 6})
    assert add.status_code == 201, add.text
    usage_id = add.json()[0]["usage_id"]

    blocked = client.put(f"/api/batch-pack-lots/materials/{usage_id}", headers=admin_h, json={"quantity": 15})
    assert blocked.status_code == 409, blocked.text
    assert _lot_id_by_code(client, admin_h, "LOT-MATUPDSHORT-PX")["quantity"] == 4


def test_pack_lot_material_delete_allowed_after_kcs_approve_blocked_after_ebr_lock(client, admin_h):
    """KCS duyệt lô thành phẩm (approved=True) KHÔNG còn chặn xóa/sửa NVL nữa — chỉ hồ sơ EBR
    đã PHÊ DUYỆT & KHÓA (locked) mới chặn (đổi từ quy tắc cũ 2026-09-21, theo yêu cầu người dùng
    2026-10-06: "cho phép sửa khi KCS duyệt, chỉ không được sửa khi đã phê duyệt và khóa hồ sơ")."""
    _batch, _tank_id, filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "MATDEL")
    fp_id = _make_finished_product(client, admin_h, "CHIETMATDEL")
    pack = client.post("/api/batch-pack-lots", headers=admin_h,
                       json={"from_bbt": to_bbt, "qty": 200, "pack_lot_code": "PKG-CHIET-MATDEL", "lot_no": "LOT-CHIET-MATDEL",
                             "finished_product_id": fp_id, "line": "CL01"})
    assert pack.status_code == 201, pack.text
    pack_lot_id = pack.json()["pack_lot_id"]

    mat = client.post("/api/materials", headers=admin_h,
                      json={"code": "MAT-MATDEL", "name": "CO2 test xóa", "uom": "kg"})
    material_id = mat.json()["material_id"]
    recv = client.post("/api/warehouse/receive", headers=admin_h,
                       json={"lot_code": "LOT-MATDEL-PX", "material_id": material_id,
                             "quantity": 20, "uom": "kg", "location": "Kho phân xưởng"})
    assert recv.status_code == 200, recv.text

    upd = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h,
                     json={"ca1_qty": 200, "ca1_end_at": utcnow().isoformat()})
    assert upd.status_code == 200, upd.text
    add = client.post(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h,
                      json={"material_id": material_id, "quantity": 5})
    assert add.status_code == 201, add.text
    usage_id = add.json()[0]["usage_id"]

    appr = client.post(f"/api/batch-pack-lots/{pack_lot_id}/approve", headers=admin_h)
    assert appr.status_code == 200, appr.text

    allowed = client.delete(f"/api/batch-pack-lots/materials/{usage_id}", headers=admin_h)
    assert allowed.status_code == 204, allowed.text

    # Thêm lại rồi khóa hồ sơ EBR — lúc này mới thực sự bị chặn.
    add2 = client.post(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h,
                       json={"material_id": material_id, "quantity": 3})
    assert add2.status_code == 201, add2.text
    usage_id2 = add2.json()[0]["usage_id"]
    sign = client.post(f"/api/batch-pack-lots/{pack_lot_id}/ebr/sign", headers=admin_h,
                       json={"password": "AdminTest123", "meaning": "Xác nhận chiết đạt", "reason": ""})
    assert sign.status_code == 200, sign.text
    lock = client.post(f"/api/batch-pack-lots/{pack_lot_id}/ebr/lock", headers=admin_h,
                       json={"password": "AdminTest123", "reason": "Chiết hoàn tất"})
    assert lock.status_code == 200, lock.text

    blocked = client.delete(f"/api/batch-pack-lots/materials/{usage_id2}", headers=admin_h)
    assert blocked.status_code == 409, blocked.text
    blocked_upd = client.put(f"/api/batch-pack-lots/materials/{usage_id2}", headers=admin_h, json={"quantity": 1})
    assert blocked_upd.status_code == 409, blocked_upd.text


def test_pack_lot_shifts_qty_and_time_editable_repeatedly(client, admin_h):
    _batch, _tank_id, _filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "SHIFT")
    fp_id = _make_finished_product(client, admin_h, "CHIETSHIFT")
    pack = client.post("/api/batch-pack-lots", headers=admin_h,
                       json={"from_bbt": to_bbt, "qty": 900, "pack_lot_code": "PKG-CHIET-SHIFT",
                             "lot_no": "LOT-CHIET-SHIFT", "finished_product_id": fp_id, "line": "CL01"})
    assert pack.status_code == 201, pack.text
    pack_lot_id = pack.json()["pack_lot_id"]
    assert pack.json()["ca1_qty"] is None and pack.json()["ca1_start_at"] is None

    upd = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h, json={
        "ca1_qty": 500, "ca1_start_at": "2026-08-31T08:00:00", "ca1_end_at": "2026-08-31T16:00:00",
        "ca2_qty": 400, "ca2_start_at": "2026-08-31T16:00:00", "ca2_end_at": "2026-09-01T00:00:00",
    })
    assert upd.status_code == 200, upd.text
    body = upd.json()
    assert body["ca1_qty"] == 500 and body["ca1_start_at"].startswith("2026-08-31T08:00:00")
    assert body["ca2_qty"] == 400
    assert body["ca3_qty"] is None   # ca3 chưa gửi -> giữ nguyên None

    fixed = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h,
                       json={"ca1_qty": 480})
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["ca1_qty"] == 480
    assert fixed.json()["ca1_start_at"].startswith("2026-08-31T08:00:00")  # field khác không gửi -> giữ nguyên
    assert fixed.json()["ca2_qty"] == 400
    assert client.get(f"/api/batch-pack-lots/{pack_lot_id}/materials", headers=admin_h).json() == []


def test_pack_lot_qty_liters_converts_to_hl_on_filter_lot(client, admin_h):
    """Số lượng cấp chiết (qty) đơn vị LÍT; lô lọc nguồn (on_hand) đơn vị hl — mọi thao tác
    tạo/sửa/xóa lô TP phải quy đổi đúng 1 hl = 100 lít khi trừ/hoàn tồn lô lọc."""
    _batch, _tank_id, filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "LITER", v_drawn=1000)
    fp_id = _make_finished_product(client, admin_h, "CHIETLITER")
    pack = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt, "qty": 25000, "pack_lot_code": "PKG-CHIET-LITER", "lot_no": "LOT-CHIET-LITER",
        "finished_product_id": fp_id, "line": "CL01"})
    assert pack.status_code == 201, pack.text
    pack_lot_id = pack.json()["pack_lot_id"]
    assert pack.json()["qty"] == 25000   # lưu nguyên đơn vị lít, không quy đổi khi hiển thị

    fl = client.get(f"/api/batch-filter-lots/{filter_lot_id}", headers=admin_h).json()
    assert fl["on_hand"] == 750.0   # 1000 hl - 250 hl (25000 lít / 100)

    upd = client.put(f"/api/batch-pack-lots/{pack_lot_id}/qty", headers=admin_h, json={"qty": 35000})
    assert upd.status_code == 200, upd.text
    fl2 = client.get(f"/api/batch-filter-lots/{filter_lot_id}", headers=admin_h).json()
    assert fl2["on_hand"] == 650.0   # 750 - 100 hl (thêm 10000 lít)

    delp = client.delete(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h)
    assert delp.status_code == 204, delp.text
    fl3 = client.get(f"/api/batch-filter-lots/{filter_lot_id}", headers=admin_h).json()
    assert fl3["on_hand"] == 1000.0


def test_tank_shows_vao_dich_dates_and_ferment_duration(client, admin_h):
    b1 = _make_batch(client, admin_h, "2")
    b2 = _make_batch(client, admin_h, "3")
    product_id = b1["product_id"]
    _existing_product = next(p for p in client.get("/api/products", headers=admin_h).json()
                             if p["product_id"] == product_id)
    upd = client.put(f"/api/products/{product_id}", headers=admin_h, json={
        "code": _existing_product["code"],
        "name": _existing_product["name"],
        "ferment_days_std": 14,
        # PUT là full-replace — phải gửi lại beer_type_id hiện có, nếu không sẽ bị NULL mất
        # (sau đó chặn cứng "Chưa chọn Loại bia" ở _derive_beer_type_ids cho các lô lọc rút từ
        # Dịch bia này ở các test CHẠY SAU trong cùng file, 2026-10-04).
        "beer_type_id": _existing_product.get("beer_type_id"),
    })
    assert upd.status_code == 200, upd.text

    # Business rule mới (merge_batches_into_tank): chỉ được gộp mẻ ĐÃ hoàn thành (completed) vào
    # tank -> cả 2 mẻ phải chạy xong TRƯỚC khi gộp, không còn cách quan sát trạng thái "dở dang"
    # (1 mẻ xong, 1 mẻ chưa) qua tank nữa như bản cũ (khi đó còn gộp được mẻ "planned").
    _run_batch_to_completed(client, admin_h, b1["batch_id"])
    _run_batch_to_completed(client, admin_h, b2["batch_id"])

    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [b1["batch_id"], b2["batch_id"]], "tank_code": "TANK-DATE-01"})
    assert tank.status_code == 201, tank.text
    tank_id = tank.json()["tank_id"]
    assert tank.json()["vao_dich_start"] is not None  # cả 2 mẻ đã "hoàn thành" (end_at) từ trước khi gộp
    assert tank.json()["vao_dich_end"] is not None    # cả 2 mẻ đã "hoàn thành" (end_at) từ trước khi gộp
    assert tank.json()["ferment_days_std"] == 14

    done = client.get(f"/api/batch-tanks/{tank_id}", headers=admin_h).json()
    assert done["vao_dich_end"] is not None
    assert done["days_elapsed"] is not None and done["days_elapsed"] >= 0
    assert done["ready_date"] is not None


def test_vao_dich_start_is_first_batch_end_minus_78_minutes(client, admin_h):
    """yêu cầu người dùng 2026-11-12 (sau khi đo thực tế đoạn "bước 9 -> kết thúc lắng xoáy" trên
    127 mẻ thật, TB 78,2 phút): "ngày vào dịch của tất cả các mẻ này, bạn lấy thời gian kết thúc
    của mẻ đầu tiên trừ đi 78 phút" — xem services/batch_pipeline.py::WHIRLPOOL_TRANSFER_MINUTES/
    _tank_out. "Mẻ đầu tiên" = mẻ có end_at SỚM NHẤT trong số các mẻ đã gộp (mẻ đầu tiên nấu
    xong là mẻ đầu tiên chuyển dịch vào tank), KHÔNG phải mẻ gộp vào trước hay mẻ có start_at sớm
    nhất."""
    from datetime import datetime, timedelta

    b1 = _make_batch(client, admin_h, "4")
    b2 = _make_batch(client, admin_h, "5")

    # Mẻ 1 chạy xong TRƯỚC (end_at sớm hơn) dù được nấu/gộp sau trong code bên dưới không quan
    # trọng thứ tự lệnh gọi — chỉ cần end_at thật sự sớm hơn.
    _run_batch_to_completed(client, admin_h, b1["batch_id"])
    b1_after = client.get(f"/api/batches/{b1['batch_id']}", headers=admin_h).json()
    _run_batch_to_completed(client, admin_h, b2["batch_id"])
    b2_after = client.get(f"/api/batches/{b2['batch_id']}", headers=admin_h).json()

    b1_end = datetime.fromisoformat(b1_after["end_at"])
    b2_end = datetime.fromisoformat(b2_after["end_at"])
    assert b1_end < b2_end, "mẻ 1 phải kết thúc trước mẻ 2 để test có ý nghĩa"

    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [b1["batch_id"], b2["batch_id"]], "tank_code": "TANK-DATE-78MIN"})
    assert tank.status_code == 201, tank.text
    vao_dich_start = datetime.fromisoformat(tank.json()["vao_dich_start"])
    expected = b1_end - timedelta(minutes=78)
    assert abs((vao_dich_start - expected).total_seconds()) < 1, (
        f"vao_dich_start={vao_dich_start} phải = end_at mẻ 1 ({b1_end}) - 78 phút, không phải "
        f"mẻ 2 ({b2_end}) hay start_at của mẻ nào")


def test_finish_pack_lot_requires_ended_at_and_sets_status_hoan_thanh(client, admin_h):
    """Bug thực tế 2026-09-23: "chiết thiếu ô trạng thái, thiếu nút hoàn thành chiết" — thêm mốc
    xác nhận riêng "Hoàn thành chiết" (finished), tách biệt khỏi status tự suy (dang_chiet/
    chiet_1_phan/chiet_het) và khỏi approved/stocked."""
    _batch, _tank_id, filter_lot_id, to_bbt = _build_approved_filter_lot(client, admin_h, "FIN")
    fp_id = _make_finished_product(client, admin_h, "CHIETFIN")
    pack = client.post("/api/batch-pack-lots", headers=admin_h,
                       json={"from_bbt": to_bbt, "qty": 200, "pack_lot_code": "PKG-CHIET-FIN", "lot_no": "LOT-CHIET-FIN",
                             "finished_product_id": fp_id, "line": "CL01"})
    assert pack.status_code == 201, pack.text
    pack_lot_id = pack.json()["pack_lot_id"]
    assert pack.json()["status"] == "dang_chiet"
    assert pack.json()["finished"] is False

    # Chưa có ca nào (ended_at rỗng) -> chưa xác nhận "Hoàn thành chiết" được.
    too_early = client.post(f"/api/batch-pack-lots/{pack_lot_id}/finish-chiet", headers=admin_h)
    assert too_early.status_code == 409, too_early.text

    upd = client.put(f"/api/batch-pack-lots/{pack_lot_id}/shifts", headers=admin_h,
                     json={"ca1_qty": 200, "ca1_end_at": utcnow().isoformat()})
    assert upd.status_code == 200, upd.text

    fin = client.post(f"/api/batch-pack-lots/{pack_lot_id}/finish-chiet", headers=admin_h)
    assert fin.status_code == 200, fin.text
    body = fin.json()
    assert body["finished"] is True
    assert body["finished_by"] == "admin"
    assert body["finished_at"] is not None
    assert body["status"] == "hoan_thanh"
    assert body["status_label"] == "Hoàn thành"

    again = client.post(f"/api/batch-pack-lots/{pack_lot_id}/finish-chiet", headers=admin_h)
    assert again.status_code == 409, again.text   # đã hoàn thành rồi, không cho bấm lần 2

    fetched = client.get(f"/api/batch-pack-lots/{pack_lot_id}", headers=admin_h).json()
    assert fetched["status"] == "hoan_thanh"


def test_list_filter_lots_chiet_status_bulk_does_not_cross_contaminate_between_lots(client, admin_h):
    """Audit hiệu năng 2026-12-02: _filter_lot_chiet_status tự truy vấn BatchPackLot riêng cho
    TỪNG lô lọc (N+1, bên trong list_filter_lots) — fix 2026-10-08 (_refilter_targets) chỉ gộp
    được 1 trong 2 N+1 của _stamp_filter_lot_label, bỏ sót chỗ này. Sau khi gộp thành tra theo
    dict nhóm sẵn (pack_lots_bulk), dựng 2 LÔ LỌC ĐỘC LẬP ở 2 trạng thái chiết KHÁC NHAU
    ("dang_chiet" vs "chiet_het") rồi đọc qua list — phải KHÔNG bị lẫn/map sai giữa 2 lô."""
    _batch_a, _tank_a, filter_lot_a, to_bbt_a = _build_approved_filter_lot(client, admin_h, "BULKCHIET-A", v_drawn=900)
    _batch_b, _tank_b, filter_lot_b, to_bbt_b = _build_approved_filter_lot(client, admin_h, "BULKCHIET-B", v_drawn=900)
    fp_a = _make_finished_product(client, admin_h, "BULKCHIET-A")
    fp_b = _make_finished_product(client, admin_h, "BULKCHIET-B")

    # Lô A: tách Lô TP CHƯA ghi ca nào -> vẫn "dang_chiet".
    pack_a = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt_a, "qty": 20000, "pack_lot_code": "PKG-BULKCHIET-A",
        "lot_no": "LOTBIA-BULKCHIET-A", "finished_product_id": fp_a, "line": "CL01",
    })
    assert pack_a.status_code == 201, pack_a.text

    # Lô B: tách Lô TP rút HẾT (900hl) -> tồn về 0, CÓ ghi ca (ca_total > 0, _pack_lot_status mới
    # xét tới fl.on_hand) -> "chiet_het".
    pack_b = client.post("/api/batch-pack-lots", headers=admin_h, json={
        "from_bbt": to_bbt_b, "qty": 90000, "pack_lot_code": "PKG-BULKCHIET-B",
        "lot_no": "LOTBIA-BULKCHIET-B", "finished_product_id": fp_b, "line": "CL01",
    })
    assert pack_b.status_code == 201, pack_b.text
    shift_b = client.put(f"/api/batch-pack-lots/{pack_b.json()['pack_lot_id']}/shifts", headers=admin_h,
                         json={"ca1_qty": 5000, "ca1_end_at": "2026-09-25T08:00:00"})
    assert shift_b.status_code == 200, shift_b.text

    listed = client.get("/api/batch-filter-lots", headers=admin_h).json()
    row_a = next(l for l in listed if l["filter_lot_id"] == filter_lot_a)
    row_b = next(l for l in listed if l["filter_lot_id"] == filter_lot_b)
    assert row_a["chiet_status"] == "dang_chiet"
    assert row_b["chiet_status"] == "chiet_het"

    # Mirror cho list_pack_lots (GET /batch-pack-lots): "Lô TP" của filter_lot A còn tồn xa 0 ->
    # "dang_chiet" (chưa ghi ca nào); của filter_lot B tồn đã về 0 -> "chiet_het" — 2 filter_lot_bulk
    # entry khác nhau không được lẫn giữa 2 dòng.
    pack_listed = client.get("/api/batch-pack-lots", headers=admin_h).json()
    pack_row_a = next(p for p in pack_listed if p["pack_lot_code"] == "PKG-BULKCHIET-A")
    pack_row_b = next(p for p in pack_listed if p["pack_lot_code"] == "PKG-BULKCHIET-B")
    assert pack_row_a["status"] == "dang_chiet"
    assert pack_row_b["status"] == "chiet_het"
