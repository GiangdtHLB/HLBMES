"""Đa nhà máy (2 database tách biệt hoàn toàn, tài khoản dùng chung, chọn/đổi nhà máy ngay
trong phiên không cần đăng xuất) — xác nhận người dùng 2026-12-12. Xem app/site_registry.py,
app/database.py::get_db/get_identity_db, app/routers/auth.py::list_my_sites/select_site.

Kịch bản: hệ thống có 2 nhà máy — "default" (database mặc định, như Đông Mai hôm nay) và "hl"
(database RIÊNG, khai qua MES_SITES — mô phỏng Hạ Long). Kiểm tra:
1. Hệ thống CHỈ 1 nhà máy (không set MES_SITES) -> hành vi y hệt trước đây (không có gì đổi).
2. Tài khoản chỉ được vào 1 nhà máy -> tự chọn, không cần gọi /select-site.
3. Tài khoản được vào CẢ 2 -> chưa tự chọn, gọi /select-site để chuyển, đổi được giữa chừng.
4. Dữ liệu nghiệp vụ (ProductionLine qua get_db) tách biệt tuyệt đối theo nhà máy đang chọn,
   dùng NGUYÊN XI 1 endpoint không sửa gì theo nhà máy.
5. Dữ liệu tài khoản (qua get_identity_db, vd /auth/me) KHÔNG đổi dù đang chọn nhà máy nào.
"""

import json
import os
import tempfile
import time

_TMP_DEFAULT = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TMP_HL = tempfile.NamedTemporaryFile(suffix=".db", delete=False)

os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP_DEFAULT.name}"
os.environ["MES_SITES"] = json.dumps([
    {"code": "hl", "label": "Hạ Long", "database_url": f"sqlite:///{_TMP_HL.name}"},
])
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app import seed as seed_mod
from app import site_registry
from app.database import SessionLocal
from app.models.auth import User as UserModel
from app.models.lines import ProductionLine
from app.security import hash_password


@pytest.fixture(scope="module", autouse=True)
def _seeded():
    seed_mod.seed()
    # Tài khoản chỉ được vào 1 nhà máy (default) -> login phải TỰ CHỌN.
    db = SessionLocal()
    db.add(UserModel(user_id="u1", username="only_default", password_hash=hash_password("Pwd12345"),
                     full_name="Chỉ Đông Mai", job_title="VH", role="operator",
                     permissions="*", allowed_sites="default", active=True))
    # Tài khoản được vào cả 2 nhà máy -> login KHÔNG tự chọn, phải gọi /select-site.
    db.add(UserModel(user_id="u2", username="both_sites", password_hash=hash_password("Pwd12345"),
                     full_name="Cả 2 nhà máy", job_title="QTV", role="operator",
                     permissions="*", allowed_sites="default,hl", active=True))
    db.commit()
    db.close()

    # Dữ liệu nghiệp vụ KHÁC NHAU ở mỗi database, để kiểm tra tách biệt (bước 4).
    default_db = SessionLocal()
    default_db.add(ProductionLine(code="DAY1", name="Dây chiết Đông Mai", kind="line"))
    default_db.commit()
    default_db.close()

    hl_entry = site_registry.get_site("hl")
    hl_db = hl_entry.sessionmaker()
    hl_db.add(ProductionLine(code="DAY1_HL", name="Dây chiết Hạ Long", kind="line"))
    hl_db.commit()
    hl_db.close()
    yield


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def _login(client, u, p):
    r = client.post("/api/auth/login", json={"username": u, "password": p})
    assert r.status_code == 200, r.text
    return r.json()


def test_single_site_system_unchanged_for_default_admin(client):
    """Không set MES_SITES đã test ở nơi khác (test_auth_session.py) — ở ĐÂY hệ thống CÓ 2 nhà
    máy, nhưng tài khoản admin seed mặc định allowed_sites="*" nên thấy CẢ 2 lựa chọn."""
    data = _login(client, "admin", "AdminTest123")
    assert len(data["sites"]) == 2
    assert data["current_site"] is None   # nhiều lựa chọn thật -> chưa tự chọn


def test_login_auto_selects_when_only_one_site_allowed(client):
    data = _login(client, "only_default", "Pwd12345")
    assert [s["code"] for s in data["sites"]] == ["default"]
    assert data["current_site"] == "default"


def test_login_does_not_auto_select_when_multiple_sites_allowed(client):
    data = _login(client, "both_sites", "Pwd12345")
    assert {s["code"] for s in data["sites"]} == {"default", "hl"}
    assert data["current_site"] is None


def test_select_site_rejects_site_outside_allowed_sites(client):
    data = _login(client, "only_default", "Pwd12345")
    h = {"Authorization": "Bearer " + data["token"]}
    r = client.post("/api/auth/select-site", json={"site": "hl"}, headers=h)
    assert r.status_code == 403, r.text


def test_switch_site_mid_session_changes_business_data_same_query(client):
    """Đúng 1 endpoint (GET /api/auth/scope-catalog, dùng get_db) không sửa gì theo nhà máy —
    chỉ đổi nhà máy đang chọn trong phiên (không đăng xuất) thì kết quả tự đổi theo."""
    data = _login(client, "both_sites", "Pwd12345")
    h = {"Authorization": "Bearer " + data["token"]}

    r = client.post("/api/auth/select-site", json={"site": "default"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["current_site"] == "default"
    cat = client.get("/api/auth/scope-catalog", headers=h).json()
    assert any(l["key"] == "DAY1" for l in cat["lines"])
    assert not any(l["key"] == "DAY1_HL" for l in cat["lines"])

    r = client.post("/api/auth/select-site", json={"site": "hl"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["current_site"] == "hl"
    cat = client.get("/api/auth/scope-catalog", headers=h).json()
    assert any(l["key"] == "DAY1_HL" for l in cat["lines"])
    assert not any(l["key"] == "DAY1" for l in cat["lines"])


def test_identity_data_unaffected_by_selected_site(client):
    """/auth/me (get_identity_db) PHẢI trả đúng hồ sơ dù đang chọn nhà máy nào — tài khoản
    dùng chung, không nhân bản sang từng nhà máy."""
    data = _login(client, "both_sites", "Pwd12345")
    h = {"Authorization": "Bearer " + data["token"]}
    client.post("/api/auth/select-site", json={"site": "hl"}, headers=h)
    me = client.get("/api/auth/me", headers=h).json()
    assert me["username"] == "both_sites"
    assert me["current_site"] == "hl"


def test_background_job_runs_against_selected_site(client):
    """Lỗi thật đã xác nhận 2026-12-12: jobs.py worker nền từng tự mở SessionLocal() mặc định
    bất kể user đang chọn nhà máy nào -> Job ghi ở DB "hl" nhưng worker tìm trong DB "default",
    không thấy, job treo mãi "queued". Sau fix (services/jobs.py::_run nhận site_id, dùng
    sessionmaker_for_site) job phải hoàn tất (done/error) dù submit lúc đang ở nhà máy "hl"."""
    data = _login(client, "both_sites", "Pwd12345")
    h = {"Authorization": "Bearer " + data["token"]}
    client.post("/api/auth/select-site", json={"site": "hl"}, headers=h)

    r = client.post("/api/jobs", json={"kind": "ai_report", "params": {}}, headers=h)
    assert r.status_code == 201, r.text
    job_id = r.json()["job_id"]

    status = None
    for _ in range(50):
        status = client.get(f"/api/jobs/{job_id}", headers=h).json()
        if status["status"] in ("done", "error"):
            break
        time.sleep(0.1)
    assert status["status"] == "done", status


def test_ai_stream_chat_saves_conversation_in_selected_site_db(client):
    """Lỗi thật đã xác nhận 2026-12-12: /api/ai/chat/stream (conversations.py::
    stream_chat_with_memory) từng tự mở SessionLocal() mặc định bất kể user.site_id -> hỏi AI
    lúc đang ở "hl" vẫn âm thầm đọc/ghi vào DB "default". Sau fix, hội thoại phải được lưu
    đúng DB "hl" (không hiện khi xem lại từ "default") và KHÔNG hiện lẫn ở "default"."""
    data = _login(client, "both_sites", "Pwd12345")
    h = {"Authorization": "Bearer " + data["token"]}
    client.post("/api/auth/select-site", json={"site": "hl"}, headers=h)

    with client.stream("POST", "/api/ai/chat/stream",
                        json={"message": "Xin chào", "history": []}, headers=h) as resp:
        assert resp.status_code == 200
        for _ in resp.iter_lines():
            pass   # tiêu thụ hết SSE để generator chạy xong (lưu hội thoại) trước khi kiểm tra

    convs_hl = client.get("/api/ai/conversations", headers=h).json()
    assert len(convs_hl) == 1

    client.post("/api/auth/select-site", json={"site": "default"}, headers=h)
    convs_default = client.get("/api/ai/conversations", headers=h).json()
    assert len(convs_default) == 0


# ---- Đồng bộ Danh mục Nguyên vật liệu sang nhà máy khác (admin-only) — yêu cầu người dùng
# 2026-12-12, xem routers/master.py::sync_materials_to_sites + services/master_data.py. ----

def _admin_headers_on_default(client):
    data = _login(client, "admin", "AdminTest123")
    h = {"Authorization": "Bearer " + data["token"]}
    client.post("/api/auth/select-site", json={"site": "default"}, headers=h)
    return h


def test_sync_materials_requires_admin_role(client):
    """both_sites có role operator (không phải admin) -> bị chặn 403 dù được vào cả 2 nhà máy,
    vì quyết định 2026-12-12 khoá CỨNG theo role, không qua permission cấp phát riêng."""
    data = _login(client, "both_sites", "Pwd12345")
    h = {"Authorization": "Bearer " + data["token"]}
    client.post("/api/auth/select-site", json={"site": "default"}, headers=h)
    r = client.post("/api/materials/sync-sites",
                    json={"material_ids": ["khong-ton-tai"], "target_sites": ["hl"]}, headers=h)
    assert r.status_code == 403, r.text


def test_sync_materials_rejects_syncing_to_own_site(client):
    h = _admin_headers_on_default(client)
    mat = client.post("/api/materials", json={"code": "SYNC-SELF", "name": "VT tự đồng bộ", "uom": "kg"},
                      headers=h).json()
    r = client.post("/api/materials/sync-sites",
                    json={"material_ids": [mat["material_id"]], "target_sites": ["default"]}, headers=h)
    assert r.status_code == 409, r.text


def test_sync_materials_rejects_unknown_target_site(client):
    h = _admin_headers_on_default(client)
    mat = client.post("/api/materials", json={"code": "SYNC-UNK", "name": "VT nhà máy lạ", "uom": "kg"},
                      headers=h).json()
    r = client.post("/api/materials/sync-sites",
                    json={"material_ids": [mat["material_id"]], "target_sites": ["khong-ton-tai"]}, headers=h)
    assert r.status_code == 404, r.text


def test_sync_materials_creates_then_skips_existing_code_at_target_site(client):
    """Tạo mới ở Đông Mai ("default") -> đồng bộ sang "hl": chưa có thì TẠO MỚI (khớp theo code,
    material_id ở "hl" phải KHÁC material_id ở "default" vì mỗi DB tự sinh id riêng). Đồng bộ
    LẦN 2 (dù sửa gì ở Đông Mai) -> mã đã có sẵn ở "hl" -> phải BỎ QUA, KHÔNG ghi đè (yêu cầu
    người dùng 2026-12-13: "Mã vật tư đã có ở trong DB của nhà máy kia thì không cho đồng bộ")."""
    h = _admin_headers_on_default(client)
    mat = client.post("/api/materials", json={
        "code": "SYNC-HL-01", "name": "Malt đồng bộ", "uom": "kg", "category": "malt",
        "stock_min": 100, "usage_stages": ["nau"]}, headers=h).json()

    r = client.post("/api/materials/sync-sites",
                    json={"material_ids": [mat["material_id"]], "target_sites": ["hl"]}, headers=h)
    assert r.status_code == 200, r.text
    result = r.json()["results"][0]
    assert result["site"] == "hl"
    assert result["created"] == ["SYNC-HL-01"]
    assert result["skipped"] == []

    from app.models.master import Material as MaterialModel
    hl_entry = site_registry.get_site("hl")
    hl_db = hl_entry.sessionmaker()
    try:
        hl_mat = hl_db.query(MaterialModel).filter(MaterialModel.code == "SYNC-HL-01").one()
        assert hl_mat.material_id != mat["material_id"]
        assert hl_mat.name == "Malt đồng bộ"
        assert hl_mat.category == "malt"
        assert hl_mat.stock_min == 100
        assert hl_mat.usage_stages == ["nau"]
    finally:
        hl_db.close()

    # Sửa ở Đông Mai rồi đồng bộ lần 2 -> mã đã tồn tại ở "hl" -> BỎ QUA, không ghi đè.
    client.put(f"/api/materials/{mat['material_id']}", json={
        "code": "SYNC-HL-01", "name": "Malt đồng bộ (đã sửa)", "uom": "kg", "category": "malt",
        "stock_min": 250, "usage_stages": ["nau", "len_men"]}, headers=h)
    r2 = client.post("/api/materials/sync-sites",
                     json={"material_ids": [mat["material_id"]], "target_sites": ["hl"]}, headers=h)
    result2 = r2.json()["results"][0]
    assert result2["created"] == []
    assert result2["skipped"] == ["SYNC-HL-01"]

    hl_db3 = hl_entry.sessionmaker()
    try:
        hl_mat2 = hl_db3.query(MaterialModel).filter(MaterialModel.code == "SYNC-HL-01").one()
        assert hl_mat2.material_id == hl_mat.material_id   # vẫn đúng 1 dòng, không tạo trùng
        assert hl_mat2.name == "Malt đồng bộ"   # KHÔNG bị ghi đè — giữ nguyên bản cũ ở "hl"
        assert hl_mat2.stock_min == 100
        assert hl_mat2.usage_stages == ["nau"]
    finally:
        hl_db3.close()
