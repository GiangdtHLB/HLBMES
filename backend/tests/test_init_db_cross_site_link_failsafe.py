"""Lỗi khi tự liên kết "Nhà máy khác" lúc khởi động (nhà máy phụ mất kết nối, chưa migrate,
đổi mật khẩu SQL...) KHÔNG được làm init_db nổ -> cả app (kể cả nhà máy mặc định) không khởi
động được (gate IT 2026-12-17)."""
from app import database


def test_init_db_survives_cross_site_link_failure(monkeypatch, caplog):
    def boom():
        raise RuntimeError("NMHLMES login failed (giả lập)")
    monkeypatch.setattr(database, "_ensure_cross_site_factory_locations", boom)
    database.init_db()   # không được raise
    assert any("Nhà máy khác" in r.getMessage() for r in caplog.records)
