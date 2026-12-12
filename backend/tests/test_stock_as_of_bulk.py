"""Audit hiệu năng 2026-12-02 (production mes-dma.biahalong.com, module "Kho NVL công ty"):
GET /warehouse/requests mất 26s/175 phiếu + FE "Xuất theo đề nghị" tự gọi 29 lần
/stock/as-of/lots riêng — cả 2 đều do gọi lặp lại _stock_at_company_as_of/lot_on_hand_as_of
(dựng lại TOÀN BỘ lịch sử StockMovement CẢ NHÀ MÁY) cho TỪNG mốc "Ngày đề nghị nhận kho" khác
nhau (gần như không phiếu nào trùng ngày).

Thêm _lot_balances_as_of_bulk/lot_on_hand_as_of_bulk/_stock_at_company_as_of_bulk: CHỈ quét lịch
sử của các vật tư cần + tính cho NHIỀU mốc as_of từ 1 LẦN TẢI DỮ LIỆU duy nhất. Vì đây là logic tự
suy diễn lại (không tái dùng y hệt hàm gốc, chỉ tách phần tính toán thuần dùng chung qua
_compute_lot_balances) nên bài test này so sánh TỪNG KẾT QUẢ của bản bulk với bản gốc (gọi riêng
từng mốc/từng vật tư) trên 1 kịch bản thật (nhập kho nhiều đợt + xuất tự do + điều chuyển tách/gộp
lô) — phải khớp TUYỆT ĐỐI, không chỉ "gần đúng"."""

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
from app.database import SessionLocal
from app.common import utcnow
from app.services import warehouse as warehouse_svc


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


def _create_material(client, admin_h, code):
    r = client.post("/api/materials", headers=admin_h,
                    json={"code": code, "name": f"Vật tư {code}", "uom": "kg", "category": "other"})
    assert r.status_code == 201, r.text
    return r.json()["material_id"]


@pytest.fixture(scope="module")
def scenario(client, admin_h, thukho_h):
    """Dựng timeline thật: 2 vật tư, nhiều đợt nhập, 1 xuất tự do, 2 lượt điều chuyển (tách lô
    rồi gộp tiếp vào lô anh em đã tách) — trả về material_id của từng vật tư + 5 mốc as_of mốc
    ranh giới rõ ràng giữa các sự kiện, để so sánh bulk vs gốc."""
    now = utcnow()
    mat1 = _create_material(client, admin_h, "ASOFBULK-MAT1")
    mat2 = _create_material(client, admin_h, "ASOFBULK-MAT2")

    t1 = now - timedelta(days=10)
    l1 = client.post("/api/warehouse/receive", headers=thukho_h,
                     json={"lot_code": "ASOFBULK-L1", "material_id": mat1, "quantity": 50, "uom": "kg",
                          "location": "Kho công ty", "received_at": t1.isoformat()}).json()["lot_id"]
    l3 = client.post("/api/warehouse/receive", headers=thukho_h,
                     json={"lot_code": "ASOFBULK-L3", "material_id": mat2, "quantity": 100, "uom": "kg",
                          "location": "Kho công ty", "received_at": t1.isoformat()}).json()["lot_id"]

    t2 = now - timedelta(days=8)
    client.post("/api/warehouse/receive", headers=thukho_h,
               json={"lot_code": "ASOFBULK-L2", "material_id": mat1, "quantity": 30, "uom": "kg",
                    "location": "Kho công ty", "received_at": t2.isoformat()})

    t3 = now - timedelta(days=5)
    issue_r = client.post("/api/warehouse/issue", headers=admin_h,
                          json={"lot_id": l3, "quantity": 10, "mode": "tu_do", "issued_at": t3.isoformat()})
    assert issue_r.status_code == 200, issue_r.text

    as_of_0 = t1 - timedelta(days=1)
    as_of_1 = t1 + timedelta(days=1)                                 # giữa t1/t2
    as_of_2 = t2 + timedelta(days=1)                                 # giữa t2/t3
    as_of_3 = t3 + timedelta(days=1)                                 # giữa t3/t4 (trước điều chuyển)

    # Điều chuyển XẢY RA Ở "BÂY GIỜ" thật (API /transfer không cho tự khai ts) — tách 20kg từ L1
    # rồi gộp thêm 5kg nữa vào CÙNG lô đích đã tách (merge-into-existing-sibling).
    before_transfer = utcnow()
    tr1 = client.post("/api/warehouse/transfer", headers=thukho_h,
                     json={"lot_id": l1, "quantity": 20, "location_to": "Kho phân xưởng"})
    assert tr1.status_code == 200, tr1.text
    tr2 = client.post("/api/warehouse/transfer", headers=thukho_h,
                     json={"lot_id": l1, "quantity": 5, "location_to": "Kho phân xưởng"})
    assert tr2.status_code == 200, tr2.text
    after_transfer = utcnow()

    return {"mat1": mat1, "mat2": mat2,
           "as_of_points": [as_of_0, as_of_1, as_of_2, as_of_3, before_transfer, after_transfer]}


def _assert_lot_on_hand_matches(db, material_ids, as_of_points, location):
    bulk = warehouse_svc.lot_on_hand_as_of_bulk(db, material_ids, as_of_points, location)
    for as_of in as_of_points:
        expected_all = warehouse_svc.lot_on_hand_as_of(db, as_of, location)
        expected = sorted((r["lot_id"], round(r["quantity"], 4)) for r in expected_all
                         if r["material_id"] in material_ids)
        got = sorted((r["lot_id"], round(r["quantity"], 4)) for r in bulk[as_of])
        assert got == expected, f"Lệch tại as_of={as_of!r} (location={location!r}): bulk={got} vs gốc={expected}"


def test_lot_on_hand_as_of_bulk_matches_original_per_date_kho_cong_ty(scenario):
    db = SessionLocal()
    try:
        _assert_lot_on_hand_matches(db, {scenario["mat1"], scenario["mat2"]}, scenario["as_of_points"], "Kho công ty")
    finally:
        db.close()


def test_lot_on_hand_as_of_bulk_matches_original_per_date_kho_phan_xuong(scenario):
    db = SessionLocal()
    try:
        _assert_lot_on_hand_matches(db, {scenario["mat1"], scenario["mat2"]}, scenario["as_of_points"], "Kho phân xưởng")
    finally:
        db.close()


def test_lot_on_hand_as_of_bulk_matches_original_no_location_filter(scenario):
    db = SessionLocal()
    try:
        _assert_lot_on_hand_matches(db, {scenario["mat1"], scenario["mat2"]}, scenario["as_of_points"], None)
    finally:
        db.close()


def test_stock_at_company_as_of_bulk_matches_original(scenario):
    db = SessionLocal()
    try:
        pairs = [(mat_id, as_of) for mat_id in (scenario["mat1"], scenario["mat2"])
                for as_of in scenario["as_of_points"]]
        bulk = warehouse_svc._stock_at_company_as_of_bulk(db, pairs)
        for mat_id, as_of in pairs:
            expected = warehouse_svc._stock_at_company_as_of(db, mat_id, as_of)
            assert bulk[(mat_id, as_of)] == expected, (
                f"Lệch tại material_id={mat_id} as_of={as_of!r}: bulk={bulk[(mat_id, as_of)]} vs gốc={expected}")
        # Khẳng định kịch bản THẬT SỰ có biến thiên qua các mốc (không phải test giả, mọi giá trị
        # bằng nhau) — ít nhất 1 cặp (material, as_of liên tiếp) phải khác nhau.
        mat1_values = [bulk[(scenario["mat1"], d)] for d in scenario["as_of_points"]]
        assert len(set(mat1_values)) > 1, "Kịch bản test không có biến thiên tồn theo ngày nào — test không có ý nghĩa"
    finally:
        db.close()


def test_stock_at_company_as_of_bulk_empty_pairs_returns_empty_dict():
    db = SessionLocal()
    try:
        assert warehouse_svc._stock_at_company_as_of_bulk(db, []) == {}
    finally:
        db.close()


def test_stock_as_of_lots_bulk_endpoint_matches_single_calls(client, admin_h, scenario):
    """Endpoint /stock/as-of/lots-bulk (dùng cho FE "Xuất theo đề nghị", thay 29 lần gọi
    /stock/as-of/lots riêng) phải trả kết quả KHỚP TUYỆT ĐỐI với gọi /stock/as-of/lots riêng cho
    từng mốc, và khoá trả về phải ĐÚNG NGUYÊN chuỗi as_of đã gửi lên (không bị lệch định dạng khi
    tra lại theo key)."""
    as_of_strs = [d.isoformat() for d in scenario["as_of_points"]]
    mat_ids = [scenario["mat1"], scenario["mat2"]]
    bulk_r = client.get("/api/warehouse/stock/as-of/lots-bulk", headers=admin_h,
                        params={"as_of_dates": ",".join(as_of_strs), "material_ids": ",".join(mat_ids),
                               "location": "Kho công ty"})
    assert bulk_r.status_code == 200, bulk_r.text
    bulk = bulk_r.json()
    assert set(bulk.keys()) == set(as_of_strs)
    for as_of_str in as_of_strs:
        single_r = client.get("/api/warehouse/stock/as-of/lots", headers=admin_h,
                              params={"as_of": as_of_str, "location": "Kho công ty"})
        assert single_r.status_code == 200, single_r.text
        expected = sorted((r["lot_id"], r["quantity"]) for r in single_r.json() if r["material_id"] in mat_ids)
        got = sorted((r["lot_id"], r["quantity"]) for r in bulk[as_of_str])
        assert got == expected, f"Lệch tại as_of={as_of_str}: bulk={got} vs gốc={expected}"
