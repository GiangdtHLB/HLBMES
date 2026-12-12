"""Audit hiệu năng 2026-12-02: list_samples (LIMS-lite, services/quality_adv.py) tự truy vấn
QualityResult riêng cho TỪNG mẫu chỉ để đếm số kết quả (result_count) — N+1, cùng lớp lỗi đã sửa
ở warehouse.py/batch_pipeline.py. Hiện chưa có màn hình nào gọi API này (frontend chưa nối), nên
N thực tế = 0, nhưng sửa cho triệt để để không thành bẫy khi tính năng được dùng. QualityResult.
sample_id lưu THẬT RA là Sample.sample_code (quy ước có sẵn, không phải khoá chính Sample.sample_id)
— bài test này xác nhận bản gộp vẫn so khớp ĐÚNG quy ước đó, không lẫn result_count giữa 2 mẫu."""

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


def _sample_batch_id(client, admin_h):
    return client.get("/api/batches", headers=admin_h).json()[0]["batch_id"]


def test_list_samples_result_count_bulk_does_not_cross_contaminate(client, admin_h):
    batch_id = _sample_batch_id(client, admin_h)

    sa = client.post("/api/qc/samples", headers=admin_h,
                     json={"scope_type": "batch", "scope_id": batch_id, "sample_code": "SMP-BULK-A"})
    assert sa.status_code == 201, sa.text
    sb = client.post("/api/qc/samples", headers=admin_h,
                     json={"scope_type": "batch", "scope_id": batch_id, "sample_code": "SMP-BULK-B"})
    assert sb.status_code == 201, sb.text

    # Mẫu A: 2 kết quả; mẫu B: 1 kết quả — khác nhau để lộ nếu bị lẫn/map sai.
    for i in range(2):
        r = client.post("/api/quality/results", headers=admin_h,
                        json={"scope_type": "batch", "scope_id": batch_id, "parameter": f"BULK-SAMPLE-PARAM-{i}",
                             "sample_id": "SMP-BULK-A", "value": 1.0})
        assert r.status_code == 201, r.text
    r = client.post("/api/quality/results", headers=admin_h,
                    json={"scope_type": "batch", "scope_id": batch_id, "parameter": "BULK-SAMPLE-PARAM-0",
                         "sample_id": "SMP-BULK-B", "value": 2.0})
    assert r.status_code == 201, r.text

    listed = client.get("/api/qc/samples", headers=admin_h).json()
    row_a = next(s for s in listed if s["sample_code"] == "SMP-BULK-A")
    row_b = next(s for s in listed if s["sample_code"] == "SMP-BULK-B")
    assert row_a["result_count"] == 2
    assert row_b["result_count"] == 1


def test_list_samples_scoped_by_scope_id_still_works(client, admin_h):
    batch_id = _sample_batch_id(client, admin_h)
    sc = client.post("/api/qc/samples", headers=admin_h,
                     json={"scope_type": "batch", "scope_id": batch_id, "sample_code": "SMP-BULK-SCOPED"})
    assert sc.status_code == 201, sc.text
    listed = client.get("/api/qc/samples", headers=admin_h, params={"scope_id": batch_id}).json()
    assert any(s["sample_code"] == "SMP-BULK-SCOPED" for s in listed)
    assert all(s["scope_id"] == batch_id for s in listed)
