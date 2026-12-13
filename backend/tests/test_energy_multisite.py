"""Test báo cáo điện SCADA ngoài theo site — xem services/energy_external.py::SITE_PURPOSE.
Site "hl"/Hạ Long đã bị gỡ 2026-09-11, bật lại 2026-12-12 theo yêu cầu người dùng (kiến trúc đa
nhà máy mới, CSDL_NL_HL cùng schema Energy/NameSys với Đông Mai)."""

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


def test_external_sites_lists_dm_and_hl(client, admin_h):
    """Bật lại site 'hl' (Hạ Long) 2026-12-12 — theo yêu cầu người dùng, CSDL_NL_HL cùng schema
    Energy/NameSys với Đông Mai nên dùng chung code, chỉ khác SqlConnection."""
    r = client.get("/api/energy/external-sites", headers=admin_h)
    assert r.status_code == 200, r.text
    sites = {row["site"]: row["label"] for row in r.json()}
    assert sites == {"dm": "Đông Mai", "hl": "Nhà Máy Hạ Long"}


def test_invalid_site_returns_domain_error(client, admin_h):
    r = client.get("/api/energy/external-bounds?site=xx", headers=admin_h)
    assert r.status_code == 409, r.text
    assert "Nhà máy không hợp lệ" in r.json()["detail"]


def test_dm_site_without_connection_gives_labeled_error(client, admin_h):
    """Chưa có SqlConnection nào gán purpose 'energy_dm' -> lỗi phải nêu rõ tên nhà máy Đông Mai."""
    r = client.get("/api/energy/external-bounds?site=dm", headers=admin_h)
    assert r.status_code == 409, r.text
    assert "Đông Mai" in r.json()["detail"]


def test_dm_purpose_resolves_own_connection(client, admin_h):
    """Tạo 1 kết nối cho Đông Mai (purpose=energy_dm) — bounds phải đi xa hơn bước resolve
    connection và không còn báo "chưa có kết nối nào được gán"."""
    c = client.post("/api/integration/connections", headers=admin_h, json={
        "name": "CSDL_NL_DM_TEST", "host": "127.0.0.1", "port": 1433,
        "database_name": "WINCC_DMA_TEST", "username": "sa", "password": "x",
        "purpose": "energy_dm", "active": True,
    })
    assert c.status_code == 201, c.text

    r_dm = client.get("/api/energy/external-bounds?site=dm", headers=admin_h)
    assert "Chưa có kết nối SQL nào được gán" not in r_dm.json().get("detail", "")
