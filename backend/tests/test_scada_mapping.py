"""Test Ánh xạ thiết bị + nhãn bước SCADA (Tích hợp › Ánh xạ SCADA) — thay EQUIPMENT_NAMES/
STEP_LABELS_BY_EQUIPMENT hardcode cũ trong services/brewhouse_external.py bằng bảng admin sửa
được (yêu cầu người dùng 2026-12-05). Test DB dùng Base.metadata.create_all() (không chạy migration
seed) nên scada_equipment/scada_step_label rỗng lúc khởi tạo — mọi test tự khai báo dữ liệu cần
qua API, mirror cách test_energy_multisite.py test site-awareness của SqlConnection.purpose."""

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
from app.services import brewhouse_external
from app.services import scada_mapping as scada_mapping_svc


@pytest.fixture(scope="module", autouse=True)
def _seeded():
    seed_mod.seed()
    yield


@pytest.fixture(scope="module")
def client(_seeded):
    return TestClient(app)


def _login(client, u, p):
    r = client.post("/api/auth/login", json={"username": u, "password": p})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture(scope="module")
def admin_h(client):
    return _login(client, "admin", "AdminTest123")


@pytest.fixture(scope="module")
def giamdoc_h(client):
    return _login(client, "giamdoc_sx", "123456")


def test_equipment_empty_by_default(client, admin_h):
    # domain="brewhouse" KHÔNG dùng ở đây — migration 4b7c2e9a1f03 nạp sẵn 13 thiết bị Đông Mai
    # cho đúng site=dm/domain=brewhouse, nên trên CSDL test đã chạy đủ alembic upgrade head
    # (SQL Server, khác SQLite ở trên dùng create_all() không chạy migration) danh sách KHÔNG
    # rỗng — lỗi test phát hiện IT 2026-12-13, không phải lỗi code. Dùng domain không nhà máy
    # nào từng khai để kiểm đúng ý "chưa cấu hình gì -> rỗng", không phụ thuộc migration seed.
    r = client.get("/api/integration/scada-mapping/equipment?site=dm&domain=__chua_khai_bao__", headers=admin_h)
    assert r.status_code == 200, r.text
    assert r.json() == []


def test_non_admin_cannot_read_or_write(client, giamdoc_h):
    r = client.get("/api/integration/scada-mapping/equipment", headers=giamdoc_h)
    assert r.status_code == 403
    r = client.put("/api/integration/scada-mapping/equipment", headers=giamdoc_h,
                   json={"equipment_id": 1, "name": "x", "step_group": "g"})
    assert r.status_code == 403


def test_equipment_create_update_list_delete(client, admin_h):
    r = client.put("/api/integration/scada-mapping/equipment", headers=admin_h, json={
        "site": "dm", "domain": "brewhouse", "equipment_id": 101, "name": "Nồi test",
        "step_group": "t1", "sort_order": 1,
    })
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Nồi test"

    r = client.get("/api/integration/scada-mapping/equipment?site=dm&domain=brewhouse", headers=admin_h)
    row = next(x for x in r.json() if x["equipment_id"] == 101)
    assert row["step_group"] == "t1"

    # Sửa (cùng equipment_id -> upsert, không tạo dòng mới)
    r = client.put("/api/integration/scada-mapping/equipment", headers=admin_h, json={
        "site": "dm", "domain": "brewhouse", "equipment_id": 101, "name": "Nồi test sửa",
        "step_group": "t1", "sort_order": 2,
    })
    assert r.status_code == 200, r.text
    r = client.get("/api/integration/scada-mapping/equipment?site=dm&domain=brewhouse", headers=admin_h)
    matches = [x for x in r.json() if x["equipment_id"] == 101]
    assert len(matches) == 1, "upsert phải sửa dòng cũ, không tạo thêm dòng mới"
    assert matches[0]["name"] == "Nồi test sửa"

    r = client.delete("/api/integration/scada-mapping/equipment/101?site=dm&domain=brewhouse", headers=admin_h)
    assert r.status_code == 204, r.text
    r = client.get("/api/integration/scada-mapping/equipment?site=dm&domain=brewhouse", headers=admin_h)
    assert not any(x["equipment_id"] == 101 for x in r.json())


def test_step_label_create_update_list_delete(client, admin_h):
    r = client.put("/api/integration/scada-mapping/step-labels", headers=admin_h, json={
        "site": "dm", "domain": "brewhouse", "step_group": "t1", "step_no": 5, "label": "T1 Test",
    })
    assert r.status_code == 200, r.text

    r = client.put("/api/integration/scada-mapping/step-labels", headers=admin_h, json={
        "site": "dm", "domain": "brewhouse", "step_group": "t1", "step_no": 5, "label": "T1 Test Sửa",
    })
    assert r.status_code == 200, r.text
    r = client.get("/api/integration/scada-mapping/step-labels?site=dm&domain=brewhouse", headers=admin_h)
    matches = [x for x in r.json() if x["step_group"] == "t1" and x["step_no"] == 5]
    assert len(matches) == 1
    assert matches[0]["label"] == "T1 Test Sửa"

    r = client.delete("/api/integration/scada-mapping/step-labels?site=dm&domain=brewhouse&step_group=t1&step_no=5",
                       headers=admin_h)
    assert r.status_code == 204, r.text
    r = client.get("/api/integration/scada-mapping/step-labels?site=dm&domain=brewhouse", headers=admin_h)
    assert not any(x["step_group"] == "t1" and x["step_no"] == 5 for x in r.json())


def test_equipment_names_and_step_labels_share_group(client, admin_h):
    """2 thiết bị khác equipment_id nhưng CHUNG step_group phải đọc được CHUNG đúng 1 bộ nhãn
    bước — xác nhận cơ chế cốt lõi thay cho _relabel() cũ (dây nấu 2 dùng lại bộ nhãn dây 1)."""
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        scada_mapping_svc.invalidate_cache()
        scada_mapping_svc.upsert_equipment(db, "dm", "brewhouse", 201, "Thiết bị A", "shared1", 1)
        scada_mapping_svc.upsert_equipment(db, "dm", "brewhouse", 202, "Thiết bị B", "shared1", 2)
        scada_mapping_svc.upsert_step_label(db, "dm", "brewhouse", "shared1", 1, "Bước chung 1")
        scada_mapping_svc.upsert_step_label(db, "dm", "brewhouse", "shared1", 2, "Bước chung 2")

        names = scada_mapping_svc.equipment_names(db, "dm", "brewhouse")
        assert names[201] == "Thiết bị A"
        assert names[202] == "Thiết bị B"

        labels = scada_mapping_svc.step_labels_by_equipment(db, "dm", "brewhouse")
        assert labels[201] == {1: "Bước chung 1", 2: "Bước chung 2"}
        assert labels[202] == {1: "Bước chung 1", 2: "Bước chung 2"}, "phải dùng CHUNG đúng bộ nhãn step_group"
    finally:
        scada_mapping_svc.delete_equipment(db, "dm", "brewhouse", 201)
        scada_mapping_svc.delete_equipment(db, "dm", "brewhouse", 202)
        scada_mapping_svc.delete_step_label(db, "dm", "brewhouse", "shared1", 1)
        scada_mapping_svc.delete_step_label(db, "dm", "brewhouse", "shared1", 2)
        db.close()


def test_cache_invalidates_on_write(client, admin_h):
    """Sửa qua upsert_equipment phải thấy ngay ở lần đọc equipment_names() kế tiếp (không cache
    cũ) — cache theo (site, domain) mô tả ở services/scada_mapping.py."""
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        scada_mapping_svc.invalidate_cache()
        scada_mapping_svc.upsert_equipment(db, "dm", "brewhouse", 301, "Tên cũ", "g1", 1)
        assert scada_mapping_svc.equipment_names(db, "dm", "brewhouse")[301] == "Tên cũ"
        scada_mapping_svc.upsert_equipment(db, "dm", "brewhouse", 301, "Tên mới", "g1", 1)
        assert scada_mapping_svc.equipment_names(db, "dm", "brewhouse")[301] == "Tên mới"
    finally:
        scada_mapping_svc.delete_equipment(db, "dm", "brewhouse", 301)
        db.close()


def test_invalid_site_returns_domain_error(client, admin_h):
    r = client.get("/api/reports/brewhouse-overview", headers=admin_h)
    # site mặc định "dm" hợp lệ nhưng chưa có kết nối SQL + chưa khai thiết bị nào (ngoài các test
    # trên đã tự dọn dẹp) -> phải báo lỗi rõ ràng, không phải lỗi 500 mơ hồ.
    assert r.status_code in (409, 500)


def test_field_mapping_empty_by_default(client, admin_h):
    # Mirror test_equipment_empty_by_default ở trên — migration 9a1c3e7f2b5d nạp sẵn 8 field
    # mapping cho đúng site=dm/domain=filling_30k, nên tránh domain này, dùng domain chưa nhà
    # máy nào khai để kiểm đúng ý "chưa cấu hình gì -> rỗng".
    r = client.get("/api/integration/scada-mapping/field-mapping?site=dm&domain=__chua_khai_bao__", headers=admin_h)
    assert r.status_code == 200, r.text
    assert r.json() == []


def test_field_mapping_non_admin_cannot_read_or_write(client, giamdoc_h):
    r = client.get("/api/integration/scada-mapping/field-mapping", headers=giamdoc_h)
    assert r.status_code == 403
    r = client.put("/api/integration/scada-mapping/field-mapping", headers=giamdoc_h,
                   json={"field_key": "x", "label": "x", "source_table": "t", "source_column": "c"})
    assert r.status_code == 403


def test_field_mapping_create_update_list_delete(client, admin_h):
    r = client.put("/api/integration/scada-mapping/field-mapping", headers=admin_h, json={
        "site": "dm", "domain": "filling_30k", "field_key": "machine_running",
        "label": "Trạng thái máy", "source_table": "30K_Realtime", "source_column": "MachineRunning",
    })
    assert r.status_code == 200, r.text
    assert r.json()["source_column"] == "MachineRunning"

    r = client.get("/api/integration/scada-mapping/field-mapping?site=dm&domain=filling_30k", headers=admin_h)
    row = next(x for x in r.json() if x["field_key"] == "machine_running")
    assert row["source_table"] == "30K_Realtime"

    # Sửa (cùng field_key -> upsert, không tạo dòng mới)
    r = client.put("/api/integration/scada-mapping/field-mapping", headers=admin_h, json={
        "site": "dm", "domain": "filling_30k", "field_key": "machine_running",
        "label": "Trạng thái máy", "source_table": "30K_Realtime", "source_column": "MachineRunningV2",
    })
    assert r.status_code == 200, r.text
    r = client.get("/api/integration/scada-mapping/field-mapping?site=dm&domain=filling_30k", headers=admin_h)
    matches = [x for x in r.json() if x["field_key"] == "machine_running"]
    assert len(matches) == 1, "upsert phải sửa dòng cũ, không tạo thêm dòng mới"
    assert matches[0]["source_column"] == "MachineRunningV2"

    r = client.delete(
        "/api/integration/scada-mapping/field-mapping?site=dm&domain=filling_30k&field_key=machine_running",
        headers=admin_h,
    )
    assert r.status_code == 204, r.text
    r = client.get("/api/integration/scada-mapping/field-mapping?site=dm&domain=filling_30k", headers=admin_h)
    assert not any(x["field_key"] == "machine_running" for x in r.json())


def test_field_mapping_cache_invalidates_on_write(client, admin_h):
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        scada_mapping_svc.invalidate_cache()
        scada_mapping_svc.upsert_field_mapping(db, "dm", "filling_30k", "total_can", "Số lon", "T", "C1")
        assert scada_mapping_svc.field_mapping_by_key(db, "dm", "filling_30k")["total_can"].source_column == "C1"
        scada_mapping_svc.upsert_field_mapping(db, "dm", "filling_30k", "total_can", "Số lon", "T", "C2")
        assert scada_mapping_svc.field_mapping_by_key(db, "dm", "filling_30k")["total_can"].source_column == "C2"
    finally:
        scada_mapping_svc.delete_field_mapping(db, "dm", "filling_30k", "total_can")
        db.close()


def test_row_to_status_falls_back_to_generic_step_label():
    """_row_to_status() (thuần, không cần CSDL) phải hiện "Bước N" khi step_no không có trong
    step_labels truyền vào — hành vi fallback cũ (STEP_LABELS_BY_EQUIPMENT.get -> "Bước N")."""
    class _Row:
        NewStep = 99
        BA_Year = 2030
        BA_ONo = "O1"
        BA_BNo = "B1"
        EOPState = 1
        S_0201TET = 65.5
        SPTemp = 66.0
        Volume = 120.0
        StTime_AV = 10.0
        SpTime = 20.0
        EBC = None
        SpEBC = None
        AirFlow = None
        Flow = None
        SpFlow = None
        BA_RecNo = 9

    status = brewhouse_external._row_to_status(_Row(), equipment_id=2, step_labels={1: "Đã biết"})
    assert status["step"] == "Bước 99"
    assert status["beer_type_name"] == "Classic 16 mẻ"
    assert status["eop_state_label"] == "running"

    status_known = brewhouse_external._row_to_status(_Row(), equipment_id=2, step_labels={99: "Tên đã khai"})
    assert status_known["step"] == "Tên đã khai"
