"""Entrypoint dev cho tiến trình MES chính (cổng 8077, launch.json::"mes") — khai thêm nhà máy
"hl" (Hạ Long) qua MES_SITES TRƯỚC khi uvicorn khởi động, vì launch.json không có chỗ khai biến
môi trường riêng cho từng cấu hình. Dùng mes.db (DB dev thật, có sẵn dữ liệu) làm "default"
(Đông Mai) và SQL Server thật của Hạ Long (NMHLMES, do Cường/IT cấp — xem chat 2026-12-02) làm
"hl" — đã chạy `alembic upgrade head` lên DB này 2026-12-12, trống hoàn toàn (0 dòng), an toàn
để thử đăng nhập/chuyển đổi nhà máy (chỉ đọc).

Connection string THẬT (có mật khẩu) nằm ở backend/.env.local (gitignore qua .env.* — KHÔNG
commit) để không lọt mật khẩu vào file theo dõi bởi git, đọc qua biến MES_SITES_HL_DATABASE_URL.
"""

import json
import os
import sys

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(_BACKEND_DIR)             # để "sqlite:///mes.db" trỏ đúng backend/mes.db (DB dev thật)
sys.path.insert(0, _BACKEND_DIR)   # để import được "app.main" dù cwd gốc là repo root


def _load_env_local(path: str) -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())


_load_env_local(os.path.join(_BACKEND_DIR, ".env.local"))

_hl_url = os.environ.get("MES_SITES_HL_DATABASE_URL")
if _hl_url:
    os.environ["MES_SITES"] = json.dumps([
        {"code": "hl", "label": "Nhà Máy Hạ Long", "database_url": _hl_url},
    ])
else:
    print("CANH BAO: thieu backend/.env.local (MES_SITES_HL_DATABASE_URL) - chay don nha may.")

import uvicorn

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=8077)
