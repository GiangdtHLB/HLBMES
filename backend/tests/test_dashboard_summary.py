"""Test GET /api/reports/dashboard-summary đếm "Lệnh nấu" theo Lệnh sản xuất (BrewOrder) —
sau khi bỏ lớp "lệnh nấu lớn" (BrewMasterOrder), mỗi BrewOrder đứng phẳng, đếm thẳng 1:1 với
số lệnh người dùng thực sự tạo ra (services/dashboard.py::production_summary)."""

import os
import tempfile

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models.batch_pipeline import BatchTank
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
def lager_product_id(client, admin_h):
    products = client.get("/api/products", headers=admin_h).json()
    return next(p["product_id"] for p in products if p["code"] == "BIA-LAGER")


def test_dashboard_counts_brew_orders(client, admin_h, lager_product_id):
    before = client.get("/api/reports/dashboard-summary", headers=admin_h).json()

    created1 = client.post("/api/brewing/orders", headers=admin_h, json={
        "order_code": "LN-DASH-TEST-1", "product_id": lager_product_id, "auto_from_bom": False, "planned_volume_hl": 100.0})
    assert created1.status_code == 201, created1.text
    created2 = client.post("/api/brewing/orders", headers=admin_h, json={
        "order_code": "LN-DASH-TEST-2", "product_id": lager_product_id, "auto_from_bom": False, "planned_volume_hl": 100.0})
    assert created2.status_code == 201, created2.text

    after = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after["lenh_nau"]["total"] == before["lenh_nau"]["total"] + 2


def _make_batch(client, admin_h, batch_code):
    rid = client.get("/api/recipes", headers=admin_h).json()[0]["recipe_id"]
    vers = client.get(f"/api/recipes/{rid}/versions", headers=admin_h).json()
    v = next(x for x in vers if x["state"] == "effective")
    oid = client.get("/api/brewing/orders", headers=admin_h).json()[0]["brew_order_id"]
    b = client.post("/api/batches", headers=admin_h,
                    json={"order_id": oid, "recipe_version_id": v["version_id"],
                          "batch_code": batch_code, "planned_qty": 1000, "allow_shortage": True})
    assert b.status_code == 201, b.text
    return b.json()["batch_id"]


def _run_batch_to_completed(client, admin_h, batch_id):
    for target in ("ready", "running"):
        r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": target})
        assert r.status_code == 200, r.text
    aq = client.post(f"/api/batches/{batch_id}/actual-qty", headers=admin_h, json={"actual_qty": 1000})
    assert aq.status_code == 200, aq.text
    fin = client.post(f"/api/batches/{batch_id}/finish", headers=admin_h, json={})
    assert fin.status_code == 200, fin.text
    r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "completed"})
    assert r.status_code == 200, r.text


def test_dashboard_stat_cards_source_from_new_batch_pipeline(client, admin_h):
    """6 thẻ "Lệnh & mẻ sản xuất" phải phản ánh pipeline "Mẻ sản xuất" mới (BatchExecution/
    BatchTank/BatchFilterLot(Batch)/BatchPackLot), không phải module Nấu-Lọc-Chiết cũ. "Mẻ nấu"/
    "Mẻ lọc"/"Mẻ chiết" đều hiện TỔNG SỐ cộng dồn (yêu cầu người dùng 2026-09-02: "hiển thị tất
    cả số lượng ra, bên dưới có ghi chú rồi" — total KHÔNG giảm khi 1 mẻ hoàn thành, chỉ chuyển
    từ "đang thực hiện" sang "hoàn thành" trong phần ghi chú). Riêng "Tank đang lên men" CHỈ tính
    tank còn đúng nghĩa đang lên men (status "len_men"/"cho_loc") — tank đã bị rút dịch (dù chỉ
    một phần) đã sang công đoạn Lọc, không tính vào đây nữa (yêu cầu người dùng 2026-09-02: "tank
    đang lọc mà lại vẫn hiển thị đang lên men")."""
    before = client.get("/api/reports/dashboard-summary", headers=admin_h).json()

    # Mẻ nấu: total LUÔN tăng khi tạo mẻ, dù "running" hay đã "completed" — chỉ phần ghi chú
    # (hoàn thành/đang thực hiện) đổi theo trạng thái thật.
    batch_id = _make_batch(client, admin_h, None)
    r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "ready"})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "running"})
    assert r.status_code == 200, r.text
    after_running = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_running["me_nau"]["total"] == before["me_nau"]["total"] + 1
    assert after_running["me_nau"]["dang_thuc_hien"] == before["me_nau"]["dang_thuc_hien"] + 1
    assert after_running["me_nau"]["hoan_thanh"] == before["me_nau"]["hoan_thanh"]

    aq = client.post(f"/api/batches/{batch_id}/actual-qty", headers=admin_h, json={"actual_qty": 1000})
    assert aq.status_code == 200, aq.text
    fin = client.post(f"/api/batches/{batch_id}/finish", headers=admin_h, json={})
    assert fin.status_code == 200, fin.text
    r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "completed"})
    assert r.status_code == 200, r.text
    after_batch_done = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_batch_done["me_nau"]["total"] == before["me_nau"]["total"] + 1  # total KHÔNG đổi khi xong
    assert after_batch_done["me_nau"]["hoan_thanh"] == before["me_nau"]["hoan_thanh"] + 1

    # Tank đang lên men: tank mới tạo (chưa rút gì) -> tính là đang lên men; rút MỘT PHẦN dịch
    # (chuyển sang "loc_1_phan", đã sang công đoạn Lọc) -> KHÔNG còn tính là đang lên men nữa,
    # dù total (số tank vật lý trong Danh mục) không đổi.
    line = client.post("/api/lines", headers=admin_h,
                       json={"code": "FV-DASHNEW-1", "name": "Tank dashnew", "kind": "tank"})
    assert line.status_code == 201, line.text
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch_id], "tank_code": "TANK-DASHNEW-1", "tank_lm": "FV-DASHNEW-1"})
    assert tank.status_code == 201, tank.text
    tank_id = tank.json()["tank_id"]
    after_tank = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_tank["tank_len_men"]["total"] == before["tank_len_men"]["total"] + 1
    assert after_tank["tank_len_men"]["dang_su_dung"] == before["tank_len_men"]["dang_su_dung"] + 1

    bbt = client.post("/api/lines", headers=admin_h,
                      json={"code": "BBT-DASHNEW-1", "name": "BBT dashnew", "kind": "tank_bbt"})
    assert bbt.status_code == 201, bbt.text
    draw = client.post("/api/batch-filter-lots", headers=admin_h, json={
        "filter_lot_code": "FLOT-DASHNEW-1", "to_bbt": "BBT-DASHNEW-1",
        "sources": [{"source_type": "tank", "source_tank_id": tank_id}],
        "category": "Bia lon",
    })
    assert draw.status_code == 201, draw.text
    filter_lot_id = draw.json()["filter_lot_id"]
    src = client.get(f"/api/batch-filter-lots/{filter_lot_id}/sources", headers=admin_h).json()[0]
    batches = client.get(f"/api/batch-filter-lots/{filter_lot_id}/batches", headers=admin_h).json()
    batch_link_id = batches[0]["batch_link_id"]
    # Mẻ lọc #1 vừa tạo (add_filter_lot_batch tự sinh khi tạo lô lọc) CHƯA "Kết thúc" -> total
    # tăng ngay, tính "đang thực hiện" (chưa có "hoàn thành" nào ở bước này).
    after_lot_created = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_lot_created["me_loc"]["total"] == before["me_loc"]["total"] + 1
    assert after_lot_created["me_loc"]["dang_thuc_hien"] == before["me_loc"]["dang_thuc_hien"] + 1

    # Rút MỘT PHẦN (500/1000 hl) rồi "Kết thúc" mẻ #1 -> tank chuyển "loc_1_phan" (đã sang Lọc,
    # không còn tính "đang lên men"); mẻ #1 chuyển từ "đang thực hiện" sang "hoàn thành" (total
    # "Mẻ lọc" KHÔNG đổi).
    partial = client.put(f"/api/batch-filter-lots/batches/{batch_link_id}/finish", headers=admin_h,
                        json={"draws": [{"source_link_id": src["link_id"], "dich_nha_hl": 500}],
                             "nuoc_bai_khi_hl": 0})
    assert partial.status_code == 200, partial.text
    after_partial_draw = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_partial_draw["tank_len_men"]["dang_su_dung"] == before["tank_len_men"]["dang_su_dung"]
    assert after_partial_draw["tank_len_men"]["total"] == before["tank_len_men"]["total"] + 1
    # Tank "loc_1_phan" (rút dở dang) đếm riêng vào "dang_loc" (yêu cầu người dùng 2026-09-02:
    # ghi chú thêm "số tank đang lọc") — KHÔNG gộp vào "trong" (trống thật sự).
    assert after_partial_draw["tank_len_men"]["dang_loc"] == before["tank_len_men"].get("dang_loc", 0) + 1
    assert after_partial_draw["me_loc"]["total"] == before["me_loc"]["total"] + 1
    assert after_partial_draw["me_loc"]["hoan_thanh"] == before["me_loc"]["hoan_thanh"] + 1

    # Thêm mẻ lọc #2 (CHƯA kết thúc) cho CÙNG lô lọc đó — tank vẫn "loc_1_phan" (không tính lại
    # là đang lên men), "Mẻ lọc" total tăng thêm 1 (mẻ #2, đang thực hiện).
    add2 = client.post(f"/api/batch-filter-lots/{filter_lot_id}/batches", headers=admin_h)
    assert add2.status_code == 201, add2.text
    after_batch2 = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_batch2["tank_len_men"]["dang_su_dung"] == before["tank_len_men"]["dang_su_dung"]
    assert after_batch2["me_loc"]["total"] == before["me_loc"]["total"] + 2
    assert after_batch2["me_loc"]["dang_thuc_hien"] == before["me_loc"]["dang_thuc_hien"] + 1

    # Kết thúc hẳn mẻ #2 (rút thêm cho đủ) -> chuyển sang "hoàn thành", total vẫn giữ nguyên +2.
    batch_link_id2 = add2.json()["batch_link_id"]
    fin = client.put(f"/api/batch-filter-lots/batches/{batch_link_id2}/finish", headers=admin_h,
                     json={"draws": [{"source_link_id": src["link_id"], "dich_nha_hl": 900}],
                          "nuoc_bai_khi_hl": 0})
    assert fin.status_code == 200, fin.text
    after_filter_done = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_filter_done["me_loc"]["total"] == before["me_loc"]["total"] + 2
    assert after_filter_done["me_loc"]["hoan_thanh"] == before["me_loc"]["hoan_thanh"] + 2

    pack = client.post(f"/api/batch-filter-lots/{filter_lot_id}/pack-lots", headers=admin_h,
                       json={"qty": 500, "pack_lot_code": "PKG-DASHNEW-1", "lot_no": "LOT-DASHNEW-1"})
    assert pack.status_code == 201, pack.text
    after_pack = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_pack["me_chiet"]["total"] == before["me_chiet"]["total"] + 1
    assert after_pack["me_chiet"]["hoan_thanh"] == before["me_chiet"]["hoan_thanh"]  # chưa duyệt KCS

    bna = client.get("/api/reports/bottled-not-approved", headers=admin_h).json()
    assert any(it["pack_lot_code"] == "PKG-DASHNEW-1" for it in bna["items"])


def test_dashboard_tank_reused_code_counts_latest_cycle_not_oldest(client, admin_h):
    """Bug thực tế 2026-10-13: 1 tank vật lý dùng lại qua nhiều đợt lên men khác nhau theo thời
    gian (đợt cũ đã lọc xong "da_loc_het", đợt mới đang "len_men") bị dashboard đếm NHẦM theo
    trạng thái đợt CŨ NHẤT thay vì đợt MỚI NHẤT đang chạy thật. Nguyên nhân: _batch_tank_len_men_
    counts duyệt list_tanks_out (mới nhất trước, created_at DESC) rồi gán đè `=` ở MỌI dòng cùng
    mã tank — dòng xử lý SAU CÙNG (chính là dòng CŨ NHẤT, vì duyệt giảm dần) mới là giá trị cuối
    cùng còn lại trong dict, không phải dòng mới nhất như ý đồ. Phát hiện qua dashboard thật:
    "Tank đang lên men" báo 5 trong khi tra lại đúng theo đợt mới nhất mỗi tank thì phải là 20."""
    tank_lm = "FV-DASHREUSE-1"
    line = client.post("/api/lines", headers=admin_h,
                       json={"code": tank_lm, "name": "Tank reuse test", "kind": "tank"})
    assert line.status_code == 201, line.text

    # Đợt 1 (CŨ): mẻ đã xong, gộp vào tank, rồi ép on_hand về 0 (mô phỏng đã lọc rút hết dịch)
    # -> trạng thái "da_loc_het".
    batch1_id = _make_batch(client, admin_h, None)
    _run_batch_to_completed(client, admin_h, batch1_id)
    tank1 = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch1_id], "tank_code": "TANK-DASHREUSE-OLD", "tank_lm": tank_lm})
    assert tank1.status_code == 201, tank1.text
    db = SessionLocal()
    try:
        t = db.get(BatchTank, tank1.json()["tank_id"])
        t.on_hand = 0.0
        db.commit()
    finally:
        db.close()
    mid = client.get("/api/reports/dashboard-summary", headers=admin_h).json()

    # Đợt 2 (MỚI): mẻ khác, gộp vào ĐÚNG tank vật lý đó (đợt cũ đã giải phóng vì on_hand=0 + đã
    # kết thúc) — tank vật lý không đổi (total không tăng thêm), nhưng trạng thái HIỆN TẠI phải
    # là "len_men" của đợt mới, không phải "da_loc_het" của đợt cũ.
    batch2_id = _make_batch(client, admin_h, None)
    _run_batch_to_completed(client, admin_h, batch2_id)
    tank2 = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch2_id], "tank_code": "TANK-DASHREUSE-NEW", "tank_lm": tank_lm})
    assert tank2.status_code == 201, tank2.text

    after = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after["tank_len_men"]["total"] == mid["tank_len_men"]["total"]
    assert after["tank_len_men"]["dang_su_dung"] == mid["tank_len_men"]["dang_su_dung"] + 1


def test_dashboard_tank_dang_nau_not_counted_as_trong(client, admin_h):
    """services/dashboard.py::_batch_tank_len_men_counts — tank gộp 1 mẻ nấu CHƯA kết thúc
    (status "dang_nau", xem batch_pipeline.py::_tank_status) trước đây rơi vào "trống" (dang_nap
    hardcode = 0), dù tank đó đang thật sự bị chiếm dụng bởi mẻ chưa nấu xong (audit 2026-09-06,
    người dùng phát hiện qua dashboard thật: "tank đang vào dịch... hiển thị không có số tank
    đang điền dịch"). Giờ phải đếm riêng vào `dang_nap`, KHÔNG tính vào `dang_su_dung` (chưa
    "len_men" thật) và KHÔNG tính vào `trong` (tank không hề trống)."""
    before = client.get("/api/reports/dashboard-summary", headers=admin_h).json()

    line = client.post("/api/lines", headers=admin_h,
                       json={"code": "FV-DASHNAU-1", "name": "Tank dashnau", "kind": "tank"})
    assert line.status_code == 201, line.text

    batch_id = _make_batch(client, admin_h, None)
    r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "ready"})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "running"})
    assert r.status_code == 200, r.text
    # Mẻ nấu CHƯA finish (chưa có end_at) — gộp vào tank ngay lúc còn "running" (merge_batches_
    # into_tank cho gộp ở bất kỳ trạng thái nào, mirror thực tế nấu nhiều mẻ liên tiếp).
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch_id], "tank_code": "TANK-DASHNAU-1", "tank_lm": "FV-DASHNAU-1"})
    assert tank.status_code == 201, tank.text

    after = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after["tank_len_men"]["total"] == before["tank_len_men"]["total"] + 1
    assert after["tank_len_men"]["dang_nap"] == before["tank_len_men"]["dang_nap"] + 1
    assert after["tank_len_men"]["dang_su_dung"] == before["tank_len_men"]["dang_su_dung"]
    assert after["tank_len_men"]["trong"] == before["tank_len_men"]["trong"]

    # Kết thúc mẻ nấu (end_at) -> tank hết "dang_nau", chuyển sang "len_men" thật (dang_su_dung).
    aq = client.post(f"/api/batches/{batch_id}/actual-qty", headers=admin_h, json={"actual_qty": 1000})
    assert aq.status_code == 200, aq.text
    fin = client.post(f"/api/batches/{batch_id}/finish", headers=admin_h, json={})
    assert fin.status_code == 200, fin.text
    after_finished = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_finished["tank_len_men"]["dang_nap"] == before["tank_len_men"]["dang_nap"]
    assert after_finished["tank_len_men"]["dang_su_dung"] == before["tank_len_men"]["dang_su_dung"] + 1


def test_dashboard_tank_planned_only_counted_as_dat_cho_not_trong(client, admin_h):
    """services/dashboard.py::_batch_tank_len_men_counts — tank gộp mẻ nấu CÒN "planned" (chưa
    mẻ nào thật sự chạy) phải đếm vào `dat_cho` (đã đặt chỗ, chưa nấu) — KHÔNG rơi vào `trong`
    (tank không hề trống, không cho mẻ khác gộp vào được — xem _tank_lm_occupied) và KHÔNG rơi
    vào `dang_nap` (chưa có dịch nào chảy vào, khác "dang_nau" — yêu cầu người dùng 2026-09-06)."""
    before = client.get("/api/reports/dashboard-summary", headers=admin_h).json()

    line = client.post("/api/lines", headers=admin_h,
                       json={"code": "FV-DASHPLANNED-1", "name": "Tank dashplanned", "kind": "tank"})
    assert line.status_code == 201, line.text
    batch_id = _make_batch(client, admin_h, None)   # còn "planned", chưa transition gì.
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch_id], "tank_code": "TANK-DASHPLANNED-1",
                             "tank_lm": "FV-DASHPLANNED-1"})
    assert tank.status_code == 201, tank.text

    after = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after["tank_len_men"]["total"] == before["tank_len_men"]["total"] + 1
    assert after["tank_len_men"]["dat_cho"] == before["tank_len_men"].get("dat_cho", 0) + 1
    assert after["tank_len_men"]["dang_nap"] == before["tank_len_men"]["dang_nap"]
    assert after["tank_len_men"]["dang_su_dung"] == before["tank_len_men"]["dang_su_dung"]
    assert after["tank_len_men"]["trong"] == before["tank_len_men"]["trong"]

    # Chuyển "running" -> chuyển từ dat_cho sang dang_nap.
    client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "ready"})
    r = client.post(f"/api/batches/{batch_id}/transition", headers=admin_h, json={"target": "running"})
    assert r.status_code == 200, r.text
    after_running = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after_running["tank_len_men"]["dat_cho"] == before["tank_len_men"].get("dat_cho", 0)
    assert after_running["tank_len_men"]["dang_nap"] == before["tank_len_men"]["dang_nap"] + 1


def _finish_one_me_loc(client, admin_h, suffix, dich_nha_hl, batch_seq_no=None):
    """Dựng đủ chuỗi Mẻ nấu -> Tank -> Lô lọc (pipeline mới) và "Kết thúc" 1 mẻ lọc với
    dich_nha_hl chỉ định, trả về filter_lot_id — dùng để test phân loại sản lượng lọc."""
    batch_id = _make_batch(client, admin_h, None)
    _run_batch_to_completed(client, admin_h, batch_id)
    line = client.post("/api/lines", headers=admin_h,
                       json={"code": f"FV-YIELD-{suffix}", "name": f"Tank yield {suffix}", "kind": "tank"})
    assert line.status_code == 201, line.text
    tank = client.post("/api/batch-tanks", headers=admin_h,
                       json={"batch_ids": [batch_id], "tank_code": f"TANK-YIELD-{suffix}",
                             "tank_lm": f"FV-YIELD-{suffix}"})
    assert tank.status_code == 201, tank.text
    tank_id = tank.json()["tank_id"]
    bbt = client.post("/api/lines", headers=admin_h,
                      json={"code": f"BBT-YIELD-{suffix}", "name": f"BBT yield {suffix}", "kind": "tank_bbt"})
    assert bbt.status_code == 201, bbt.text
    draw = client.post("/api/batch-filter-lots", headers=admin_h, json={
        "filter_lot_code": f"FLOT-YIELD-{suffix}", "to_bbt": f"BBT-YIELD-{suffix}",
        "sources": [{"source_type": "tank", "source_tank_id": tank_id}],
        "category": "Bia lon",
    })
    assert draw.status_code == 201, draw.text
    filter_lot_id = draw.json()["filter_lot_id"]
    src = client.get(f"/api/batch-filter-lots/{filter_lot_id}/sources", headers=admin_h).json()[0]
    batches = client.get(f"/api/batch-filter-lots/{filter_lot_id}/batches", headers=admin_h).json()
    batch_link_id = batches[0]["batch_link_id"]
    fin = client.put(f"/api/batch-filter-lots/batches/{batch_link_id}/finish", headers=admin_h,
                     json={"draws": [{"source_link_id": src["link_id"], "dich_nha_hl": dich_nha_hl}],
                          "nuoc_bai_khi_hl": 0, "batch_seq_no": batch_seq_no})
    assert fin.status_code == 200, fin.text
    return filter_lot_id


def test_low_yield_filter_alerts_source_from_new_batch_pipeline(client, admin_h):
    """Widget Dashboard "Sản lượng lọc thấp" (GET /api/reports/low-yield-filter-alerts, xem
    services/dashboard.py::low_yield_filter_alerts/_batch_filter_lot_yield_items) đổi nguồn sang
    pipeline "Mẻ sản xuất" mới (BatchFilterLotBatch), tính toán tương tự y hệt module cũ (yêu
    cầu người dùng 2026-09-02: "Sản lượng lọc thấp thì lấy theo mẻ của Lọc, tính toán tương tự
    như modul cũ") — chỉ gồm mẻ Thấp (mặc định ≤500L), sắp tăng dần theo V lọc (hụt nặng nhất
    lên đầu), không lẫn mẻ Bình thường/Cao."""
    low_filter_lot_id = _finish_one_me_loc(client, admin_h, "DASHLOW-A", 2)   # 200L -> Thấp
    lower_filter_lot_id = _finish_one_me_loc(client, admin_h, "DASHLOW-B", 1)  # 100L -> Thấp hơn
    high_filter_lot_id = _finish_one_me_loc(client, admin_h, "DASHHIGH", 25)   # 2500L -> Cao

    r = client.get("/api/reports/low-yield-filter-alerts", headers=admin_h)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["low_l"] == 500.0
    ids = {it["filter_lot_id"] for it in data["items"]}
    assert low_filter_lot_id in ids and lower_filter_lot_id in ids
    assert high_filter_lot_id not in ids
    assert all(it["classification"] == "thap" for it in data["items"])
    v_ls = [it["v_l"] for it in data["items"]]
    assert v_ls == sorted(v_ls)

    r2 = client.get("/api/reports/low-yield-filter-alerts?limit=1", headers=admin_h)
    assert len(r2.json()["items"]) == 1
    assert r2.json()["items"][0]["v_l"] == 100.0


def test_low_yield_filter_alerts_sums_same_batch_seq_no_across_filter_lots(client, admin_h):
    """1 mẻ nấu lớn có thể phải lọc qua NHIỀU lô lọc/tank khác nhau mới hết — mỗi lô lọc tự gõ
    trùng "Mẻ lọc số" (batch_seq_no) để đánh dấu cùng 1 mẻ. "V lọc" thật của mẻ đó phải là TỔNG
    của mọi lô lọc cùng batch_seq_no (yêu cầu người dùng 2026-09-30), không phải hiện N dòng
    riêng lẻ — và ngưỡng Thấp/Cao phải so với TỔNG đó, không so với từng lô lọc riêng.

    Nhóm "42": 2 lô lọc, mỗi lô 100L (tự nó đã "Thấp" — ngưỡng mặc định 500L) -> tổng 200L vẫn
    "Thấp", phải gộp thành đúng 1 dòng. Nhóm "77": 2 lô lọc, mỗi lô 300L (tự nó cũng "Thấp") NHƯNG
    tổng 600L đã vượt ngưỡng Thấp (500L) -> không còn là mẻ "Thấp" thật nữa, KHÔNG được xuất hiện
    trong danh sách cảnh báo (bug thực tế trước khi sửa: mỗi lô lọc bị báo "Thấp" riêng dù mẻ tổng
    hoàn toàn bình thường)."""
    _finish_one_me_loc(client, admin_h, "SEQ42-A", 1, batch_seq_no="42")   # 100L
    _finish_one_me_loc(client, admin_h, "SEQ42-B", 1, batch_seq_no="42")   # 100L -> tổng 200L, vẫn Thấp
    _finish_one_me_loc(client, admin_h, "SEQ77-A", 3, batch_seq_no="77")   # 300L
    _finish_one_me_loc(client, admin_h, "SEQ77-B", 3, batch_seq_no="77")   # 300L -> tổng 600L, KHÔNG còn Thấp

    r = client.get("/api/reports/low-yield-filter-alerts?days=30&limit=50", headers=admin_h)
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    seq42 = [it for it in items if it["batch_seq_no"] == "42"]
    assert len(seq42) == 1, "phải gộp thành đúng 1 dòng cho mẻ 42, không tách 2 dòng riêng"
    assert seq42[0]["v_l"] == 200.0
    assert seq42[0]["lot_count"] == 2
    assert set(seq42[0]["filter_lot_code"].split(", ")) == {"FLOT-YIELD-SEQ42-A", "FLOT-YIELD-SEQ42-B"}
    seq77 = [it for it in items if it["batch_seq_no"] == "77"]
    assert seq77 == [], "tổng mẻ 77 = 600L đã vượt ngưỡng Thấp -> không được báo động giả"


def test_dashboard_trong_thang_counts_items_created_this_month(client, admin_h, lager_product_id):
    """yêu cầu người dùng 2026-11-11: "Tính ra số theo tháng trên dashboard nữa" — mỗi thẻ (trừ
    "Tank đang lên men", không có lịch sử để cộng dồn) có thêm `trong_thang`, đếm số phát sinh
    trong THÁNG HIỆN TẠI (giờ VN). Dữ liệu tạo ngay trong test này luôn mang mốc "bây giờ" (utcnow
    mặc định) -> luôn rơi đúng tháng hiện tại, nên chỉ cần so sánh DELTA trước/sau (mirror
    test_dashboard_counts_brew_orders — không cần biết tháng/năm thật khi test chạy)."""
    before = client.get("/api/reports/dashboard-summary", headers=admin_h).json()

    created = client.post("/api/brewing/orders", headers=admin_h, json={
        "order_code": "LN-DASH-TTHANG", "product_id": lager_product_id, "auto_from_bom": False,
        "planned_volume_hl": 100.0})
    assert created.status_code == 201, created.text

    after = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    assert after["lenh_nau"]["trong_thang"] == before["lenh_nau"]["trong_thang"] + 1
    # "Tank đang lên men" không có trong_thang (snapshot trạng thái hiện tại, không phải lịch sử).
    assert "trong_thang" not in after["tank_len_men"]


def test_dashboard_thang_truoc_counts_items_from_previous_month(client, admin_h, lager_product_id, monkeypatch):
    """Bổ sung 2026-11-30: "thêm cho tôi, tháng trước/tháng này" — mỗi thẻ có thêm `thang_truoc`,
    đếm đúng tháng LIỀN TRƯỚC tháng hiện tại (giờ VN). Tạo 1 Lệnh nấu ở "hiện tại" THẬT (utcnow
    mặc định, luôn rơi đúng tháng hiện tại lúc test chạy), rồi giả lập "hiện tại" NHẢY SANG THÁNG
    SAU (monkeypatch dashboard.utcnow) để chính tháng vừa tạo đơn trở thành "tháng trước" so với
    mốc giả lập — mirror kỹ thuật monkeypatch utcnow đã dùng ở
    test_filter_line_utilization_report.py."""
    from datetime import datetime, timezone
    from app.services import dashboard as dashboard_svc

    created = client.post("/api/brewing/orders", headers=admin_h, json={
        "order_code": "LN-DASH-THANGTRUOC", "product_id": lager_product_id, "auto_from_bom": False,
        "planned_volume_hl": 100.0})
    assert created.status_code == 201, created.text
    before_fake_now = client.get("/api/reports/dashboard-summary", headers=admin_h).json()

    real_now = datetime.now(timezone.utc)
    fake_year = real_now.year + 1 if real_now.month == 12 else real_now.year
    fake_month = 1 if real_now.month == 12 else real_now.month + 1
    fake_now = real_now.replace(year=fake_year, month=fake_month, day=1, hour=0, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(dashboard_svc, "utcnow", lambda: fake_now)

    after = client.get("/api/reports/dashboard-summary", headers=admin_h).json()
    # Moi don tao "thang nay" (that) gio thanh "thang truoc" so voi moc gia lap -> thang_truoc
    # (sau) phai bang DUNG trong_thang (truoc khi gia lap), va trong_thang (sau) ve 0 vi chua co
    # gi tao trong thang gia lap moi.
    assert after["lenh_nau"]["thang_truoc"] == before_fake_now["lenh_nau"]["trong_thang"]
    assert after["lenh_nau"]["trong_thang"] == 0
    assert "thang_truoc" not in after["tank_len_men"]
