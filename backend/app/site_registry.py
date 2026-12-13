"""Đăng ký nhiều nhà máy (nhiều database tách biệt hoàn toàn) cho CÙNG 1 bộ code — xác nhận
người dùng 2026-12-12: mỗi nhà máy 1 database riêng (Cách B, không đồng bộ sống), tài khoản
dùng chung, chọn/đổi nhà máy ngay trong phiên không cần đăng xuất lại.

Khai báo qua MES_SITES (JSON) trên CẤU HÌNH SERVER — KHÔNG qua giao diện web: phần mềm phải
biết danh sách nhà máy TRƯỚC KHI kết nối được vào bất kỳ database nào (không thể tự cất danh
sách kết nối bên trong 1 database). Ví dụ (biến môi trường / .env):

    MES_SITES=[{"code":"hl","label":"Nhà Máy Hạ Long","database_url":"mssql+pyodbc://...NMHLMES..."}]

Khi MES_SITES rỗng/không đặt (mặc định hôm nay), hệ thống chỉ có đúng 1 nhà máy (site mặc
định — MES_SITE_CODE/MES_SITE_LABEL/MES_DATABASE_URL hiện có) — hành vi Y HỆT trước khi có
tính năng đa nhà máy, không ảnh hưởng gì tới deployment Đông Mai hiện tại.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import sessionmaker

from .config import SITE_CODE, SITE_LABEL, SITES_JSON


@dataclass
class SiteEntry:
    code: str
    label: str
    engine: object
    sessionmaker: object


def _load_extra_sites() -> list[dict]:
    raw = (SITES_JSON or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"MES_SITES không phải JSON hợp lệ: {exc}") from exc
    if not isinstance(data, list):
        raise RuntimeError("MES_SITES phải là JSON dạng danh sách [...].")
    for row in data:
        if not isinstance(row, dict) or not row.get("code") or not row.get("database_url"):
            raise RuntimeError('Mỗi phần tử MES_SITES cần có "code" và "database_url".')
    return data


def _build_registry() -> dict[str, SiteEntry]:
    from .database import (
        _attach_mssql_timeouts, _engine_kwargs,
        engine as default_engine, SessionLocal as default_sessionmaker,
    )
    from sqlalchemy import create_engine

    registry: dict[str, SiteEntry] = {
        SITE_CODE: SiteEntry(code=SITE_CODE, label=SITE_LABEL, engine=default_engine,
                              sessionmaker=default_sessionmaker),
    }
    for row in _load_extra_sites():
        code = row["code"]
        if code == SITE_CODE:
            raise RuntimeError(
                f'MES_SITES dùng lại mã nhà máy mặc định "{SITE_CODE}" (MES_SITE_CODE) — '
                f"đổi mã khác cho nhà máy này."
            )
        url = row["database_url"]
        eng = create_engine(url, **_engine_kwargs(url))
        _attach_mssql_timeouts(eng)
        registry[code] = SiteEntry(
            code=code, label=row.get("label") or code, engine=eng,
            sessionmaker=sessionmaker(bind=eng, autoflush=False, expire_on_commit=False, future=True),
        )
    return registry


_REGISTRY: Optional[dict[str, SiteEntry]] = None


def registry() -> dict[str, SiteEntry]:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = _build_registry()
    return _REGISTRY


def is_multi_site() -> bool:
    """True khi có từ 2 nhà máy trở lên (MES_SITES đã khai) — False = hành vi 1-database cũ."""
    return len(registry()) > 1


def list_sites() -> list[dict]:
    return [{"code": e.code, "label": e.label} for e in registry().values()]


def get_site(code: Optional[str]) -> Optional[SiteEntry]:
    if not code:
        return None
    return registry().get(code)


def default_site_code() -> str:
    return SITE_CODE
