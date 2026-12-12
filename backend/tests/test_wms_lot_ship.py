"""Xuất CẢ LÔ (nhiều pallet cùng lot_code) trong 1 lần, thay vì phải xuất từng pallet lẻ (yêu
cầu người dùng 2026-09-20 — nhiều pallet (SSCC riêng) cùng chung 1 Lô TP là bình thường theo
chuẩn GS1). Xem services/wms.py::list_lots/ship_lot, routers/wms.py GET/POST /wms/lots."""

import os
import tempfile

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
def vanhanh_h(client):
    # "vanhanh" có batch.execute nhưng KHÔNG có warehouse.issue — đúng đối tượng cần bị chặn.
    return _login(client, "vanhanh", "123456")


def _build_pallet(client, admin_h, product, lot_code, case_count, units_per_case=24):
    r = client.post("/api/wms/pallets", headers=admin_h,
                    json={"product": product, "lot_code": lot_code,
                         "case_count": case_count, "units_per_case": units_per_case})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture(scope="module")
def loc_id(client, admin_h):
    # TP-COLD (seed) có sức chứa 80 — đủ cho mọi pallet mà các test trong file này cất (putaway)
    # tại 1 thời điểm. Cần vì ship() giờ bắt buộc pallet phải ở status "stored" (đã qua
    # putaway()) trước khi xuất (audit code 2026-10-04 — sửa lỗi xuất thẳng pallet "building").
    locs = client.get("/api/wms/locations", headers=admin_h).json()
    return next(l["loc_id"] for l in locs if l["code"] == "TP-COLD")


def _putaway(client, admin_h, loc_id, pallet_id):
    r = client.post(f"/api/wms/pallets/{pallet_id}/putaway", headers=admin_h, json={"loc_id": loc_id})
    assert r.status_code == 200, r.text
    return r.json()


def test_list_lots_aggregates_multiple_pallets_same_lot(client, admin_h):
    lot_code = "LOT-AGG-01"
    _build_pallet(client, admin_h, "SKU-AGG", lot_code, 100, 24)
    _build_pallet(client, admin_h, "SKU-AGG", lot_code, 50, 24)

    lots = client.get("/api/wms/lots", headers=admin_h).json()
    row = next(l for l in lots if l["lot_code"] == lot_code)
    assert row["pallet_count"] == 2
    assert row["pallet_count_all_time"] == 2
    assert row["total_cases"] == 100 + 50
    assert row["total_cases_all_time"] == 100 + 50
    assert row["by_status"]["building"] == 2


def test_ship_lot_ships_all_pallets_and_reports_totals(client, admin_h, loc_id):
    lot_code = "LOT-SHIPALL-01"
    p1 = _build_pallet(client, admin_h, "SKU-SHIP", lot_code, 110, 24)
    p2 = _build_pallet(client, admin_h, "SKU-SHIP", lot_code, 30, 24)
    _putaway(client, admin_h, loc_id, p1["pallet_id"])
    _putaway(client, admin_h, loc_id, p2["pallet_id"])

    ship = client.post(f"/api/wms/lots/{lot_code}/ship", headers=admin_h)
    assert ship.status_code == 200, ship.text
    result = ship.json()
    assert result["pallet_count"] == 2
    assert result["total_cases"] == 110 + 30
    assert sorted(result["pallet_codes"]) == sorted([p1["pallet_code"], p2["pallet_code"]])

    pallets = client.get("/api/wms/pallets", headers=admin_h).json()
    made = [p for p in pallets if p["pallet_code"] in result["pallet_codes"]]
    assert all(p["status"] == "shipped" for p in made)

    # Lô đã xuất hết -> không còn xuất hiện trong danh sách chọn xuất.
    lots = client.get("/api/wms/lots", headers=admin_h).json()
    assert not any(l["lot_code"] == lot_code for l in lots)


def test_ship_lot_partial_ships_oldest_pallets_first_fifo(client, admin_h, loc_id):
    """Yêu cầu người dùng 2026-09-20: "300 pallet thì xuất 1 phần trước, khoảng 100 pallet...
    chọn pallet nào nhập trước thì xuất trước tự động" — xuất 1 phần theo `pallet_count`, tự
    động chọn pallet có created_at SỚM NHẤT (FIFO), không cho chọn tay từng cái."""
    lot_code = "LOT-FIFO-01"
    p1 = _build_pallet(client, admin_h, "SKU-FIFO", lot_code, 10, 24)  # nhập trước nhất
    p2 = _build_pallet(client, admin_h, "SKU-FIFO", lot_code, 20, 24)
    p3 = _build_pallet(client, admin_h, "SKU-FIFO", lot_code, 30, 24)  # nhập sau cùng
    _putaway(client, admin_h, loc_id, p1["pallet_id"])
    _putaway(client, admin_h, loc_id, p2["pallet_id"])

    ship = client.post(f"/api/wms/lots/{lot_code}/ship", headers=admin_h, json={"pallet_count": 2})
    assert ship.status_code == 200, ship.text
    result = ship.json()
    assert result["pallet_count"] == 2
    assert result["total_cases"] == 10 + 20
    assert sorted(result["pallet_codes"]) == sorted([p1["pallet_code"], p2["pallet_code"]])

    # p3 (nhập sau cùng) vẫn còn nguyên, chưa xuất — lô vẫn hiện trong danh sách với đúng 1 pallet còn lại.
    pallets = client.get("/api/wms/pallets", headers=admin_h).json()
    p3_row = next(p for p in pallets if p["pallet_code"] == p3["pallet_code"])
    assert p3_row["status"] != "shipped"
    lots = client.get("/api/wms/lots", headers=admin_h).json()
    row = next(l for l in lots if l["lot_code"] == lot_code)
    assert row["pallet_count"] == 1
    assert row["total_cases"] == 30


def test_ship_lot_partial_rejects_count_exceeding_remaining(client, admin_h):
    lot_code = "LOT-FIFO-02"
    _build_pallet(client, admin_h, "SKU-FIFO2", lot_code, 10, 24)
    _build_pallet(client, admin_h, "SKU-FIFO2", lot_code, 20, 24)

    blocked = client.post(f"/api/wms/lots/{lot_code}/ship", headers=admin_h, json={"pallet_count": 5})
    assert blocked.status_code == 409, blocked.text
    assert "chỉ còn 2 pallet" in blocked.json()["detail"]


def test_ship_lot_partial_rejects_non_positive_count(client, admin_h):
    lot_code = "LOT-FIFO-03"
    _build_pallet(client, admin_h, "SKU-FIFO3", lot_code, 10, 24)

    blocked = client.post(f"/api/wms/lots/{lot_code}/ship", headers=admin_h, json={"pallet_count": 0})
    assert blocked.status_code == 409, blocked.text


def test_ship_lot_blocked_when_no_pallets_left(client, admin_h):
    missing = client.post("/api/wms/lots/LOT-NEVER-EXISTED/ship", headers=admin_h)
    assert missing.status_code == 404, missing.text


def test_ship_lot_only_ships_unshipped_pallets_in_lot(client, admin_h, loc_id):
    """1 lô có pallet ĐÃ xuất từ trước (lẻ tay) + pallet chưa xuất — ship_lot chỉ xuất phần
    còn lại, không đụng tới pallet đã xuất rồi."""
    lot_code = "LOT-PARTIAL-01"
    p1 = _build_pallet(client, admin_h, "SKU-PARTIAL", lot_code, 40, 24)
    p2 = _build_pallet(client, admin_h, "SKU-PARTIAL", lot_code, 60, 24)
    _putaway(client, admin_h, loc_id, p1["pallet_id"])
    _putaway(client, admin_h, loc_id, p2["pallet_id"])
    already = client.post(f"/api/wms/pallets/{p1['pallet_id']}/ship", headers=admin_h)
    assert already.status_code == 200, already.text

    ship = client.post(f"/api/wms/lots/{lot_code}/ship", headers=admin_h)
    assert ship.status_code == 200, ship.text
    result = ship.json()
    assert result["pallet_count"] == 1
    assert result["pallet_codes"] == [p2["pallet_code"]]
    assert result["total_cases"] == 60


def test_ship_lot_requires_warehouse_issue_permission(client, admin_h, vanhanh_h):
    lot_code = "LOT-PERM-01"
    _build_pallet(client, admin_h, "SKU-PERM", lot_code, 10, 24)

    forbidden = client.post(f"/api/wms/lots/{lot_code}/ship", headers=vanhanh_h)
    assert forbidden.status_code == 403, forbidden.text


def test_pallet_exposes_created_at_and_shipped_at(client, admin_h, loc_id):
    """Yêu cầu người dùng 2026-09-20: "thêm cột ngày nhập kho thành phẩm, ngày xuất" — pallet
    phải trả về created_at (ngày nhập kho, có ngay lúc tạo) và shipped_at (rỗng cho tới khi
    xuất, có giá trị ngay sau khi ship())."""
    lot_code = "LOT-DATES-01"
    p = _build_pallet(client, admin_h, "SKU-DATES", lot_code, 20, 24)
    _putaway(client, admin_h, loc_id, p["pallet_id"])

    before_ship = client.get("/api/wms/pallets", headers=admin_h).json()
    row = next(x for x in before_ship if x["pallet_code"] == p["pallet_code"])
    assert row["created_at"]
    assert row["shipped_at"] is None

    ship = client.post(f"/api/wms/pallets/{p['pallet_id']}/ship", headers=admin_h)
    assert ship.status_code == 200, ship.text

    after_ship = client.get("/api/wms/pallets", headers=admin_h).json()
    row2 = next(x for x in after_ship if x["pallet_code"] == p["pallet_code"])
    assert row2["shipped_at"]


def test_pallet_and_lot_resolve_sku_name_from_product_code(client, admin_h):
    """`Pallet.product` lưu CODE của SKU (chuỗi tự do, không FK) — yêu cầu người dùng
    2026-09-20: "thêm cả tên của SKU vào cho tôi" — /wms/pallets và /wms/lots phải tra thêm
    product_name thật từ finished_product.code, không chỉ hiện mỗi mã."""
    fp = client.post("/api/finished-products", headers=admin_h,
                     json={"name": "Bia lon Cội Nguồn 330ml", "code": "SKU-NAMED-01",
                          "uom": "lon", "unit_type": "vi", "pack_size": 24})
    assert fp.status_code == 201, fp.text
    lot_code = "LOT-NAMED-01"
    p = _build_pallet(client, admin_h, "SKU-NAMED-01", lot_code, 10, 24)

    pallets = client.get("/api/wms/pallets", headers=admin_h).json()
    row = next(x for x in pallets if x["pallet_code"] == p["pallet_code"])
    assert row["product"] == "SKU-NAMED-01"
    assert row["product_name"] == "Bia lon Cội Nguồn 330ml"

    lots = client.get("/api/wms/lots", headers=admin_h).json()
    lot_row = next(l for l in lots if l["lot_code"] == lot_code)
    assert lot_row["product"] == "SKU-NAMED-01"
    assert lot_row["product_name"] == "Bia lon Cội Nguồn 330ml"


def test_list_lots_reports_first_stocked_and_last_shipped_dates(client, admin_h, loc_id):
    """Lô còn 1 pallet chưa xuất + 1 pallet đã xuất trước đó -> dòng lô vẫn hiển thị
    first_stocked_at (từ các pallet đang liệt kê) và last_shipped_at (từ pallet đã xuất cùng
    lô, dù pallet đó không còn nằm trong tập đang liệt kê)."""
    lot_code = "LOT-DATES-AGG-01"
    p1 = _build_pallet(client, admin_h, "SKU-DATES-AGG", lot_code, 40, 24)
    p2 = _build_pallet(client, admin_h, "SKU-DATES-AGG", lot_code, 60, 24)
    _putaway(client, admin_h, loc_id, p1["pallet_id"])
    ship1 = client.post(f"/api/wms/pallets/{p1['pallet_id']}/ship", headers=admin_h)
    assert ship1.status_code == 200, ship1.text

    lots = client.get("/api/wms/lots", headers=admin_h).json()
    row = next(l for l in lots if l["lot_code"] == lot_code)
    assert row["pallet_count"] == 1  # chỉ p2 (chưa xuất) còn được liệt kê
    assert row["pallet_count_all_time"] == 2  # lũy kế cả p1 đã xuất trước đó
    assert row["total_cases"] == 60  # "còn tồn chưa xuất" — chỉ p2
    assert row["total_cases_all_time"] == 40 + 60  # lũy kế cả p1 đã xuất trước đó
    assert row["first_stocked_at"]
    assert row["last_shipped_at"]  # phản ánh ngày xuất của p1, dù p1 không nằm trong tập trên
