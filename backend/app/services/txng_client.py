"""Client gọi Cổng thông tin Truy xuất nguồn gốc sản phẩm, hàng hóa Quốc gia
(quantri.truyxuatnguongoc.gov.vn) — mirror "TÀI LIỆU HƯỚNG DẪN KẾT NỐI, TÍCH HỢP, CHIA SẺ DỮ
LIỆU VỚI CƠ SỞ DỮ LIỆU CỔNG THÔNG TIN TXNG SẢN PHẨM, HÀNG HOÁ QUỐC GIA" bản 0.5 (2023, Trung
tâm Mã số, Mã vạch Quốc gia). Yêu cầu người dùng 2026-12-04: phác thảo khung tích hợp, sẵn cắm
Client Id/Secret thật để chạy thử khi được Trung tâm cấp (đăng ký kết nối là thủ tục hành
chính, không làm qua API được — xem services/txng_sync.py).

Luồng xác thực (tài liệu mục II/2.1): OAuth2 client_credentials — POST sso_url (form-urlencoded)
-> access_token (Bearer, hết hạn sau expires_in giây) -> mọi API nghiệp vụ gọi kèm header
"Authorization: Bearer <token>". Token cache trong RAM theo tiến trình (đủ dùng cho 1 instance
MES; không cần bền hoá vì xin lại rẻ và instance restart là bình thường)."""

import json
import time
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from ..errors import DomainError
from ..models.integration import TxngConfig, TxngSyncLog

_token_cache: dict = {}   # client_id -> {"token": str, "exp": epoch_seconds}


def get_config(db: Session) -> Optional[TxngConfig]:
    return db.get(TxngConfig, "default")


def is_configured(cfg: Optional[TxngConfig]) -> bool:
    return bool(cfg and cfg.enabled and cfg.client_id and cfg.client_secret)


def _fetch_token(cfg: TxngConfig) -> str:
    cached = _token_cache.get(cfg.client_id)
    if cached and cached["exp"] > time.time() + 10:
        return cached["token"]
    try:
        resp = httpx.post(cfg.sso_url, data={
            "grant_type": "client_credentials",
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
        }, timeout=15.0)
    except httpx.HTTPError as e:
        raise DomainError(f"Không gọi được {cfg.sso_url}: {e}") from e
    if resp.status_code != 200:
        raise DomainError(f"Xin token Cổng TXNG Quốc gia thất bại (HTTP {resp.status_code}): {resp.text[:500]}")
    body = resp.json()
    token = body.get("access_token")
    if not token:
        raise DomainError(f"Phản hồi xin token không có access_token: {body}")
    # Ví dụ trong tài liệu trả "access_token": "Bearer hgfn…" (đã kèm sẵn tiền tố "Bearer ") —
    # chuẩn hoá về đúng 1 header "Authorization: Bearer <token>" dù có/không tiền tố đó.
    if token.lower().startswith("bearer "):
        token = token[7:]
    expires_in = int(body.get("expires_in") or 3600)
    _token_cache[cfg.client_id] = {"token": token, "exp": time.time() + expires_in}
    return token


def test_token(cfg: TxngConfig) -> dict:
    """Xin thử 1 token để xác nhận Client Id/Secret đúng — dùng cho nút "Kiểm tra kết nối"."""
    _token_cache.pop(cfg.client_id, None)   # luôn xin mới, không trả nhầm token cache cũ
    token = _fetch_token(cfg)
    return {"ok": True, "token_preview": "…" + token[-8:] if len(token) > 8 else token}


def call(cfg: TxngConfig, method: str, path: str, json_body: dict = None) -> dict:
    """Gọi 1 API nghiệp vụ của Cổng TXNG Quốc gia (path tương đối, nối vào api_base_url)."""
    token = _fetch_token(cfg)
    url = cfg.api_base_url.rstrip("/") + "/" + path.lstrip("/")
    try:
        resp = httpx.request(method, url, json=json_body,
                             headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                             timeout=30.0)
    except httpx.HTTPError as e:
        raise DomainError(f"Không gọi được {url}: {e}") from e
    try:
        data = resp.json()
    except ValueError:
        raise DomainError(f"Phản hồi không phải JSON (HTTP {resp.status_code}): {resp.text[:500]}")
    if resp.status_code >= 400 or data.get("success") is False:
        raise DomainError(data.get("message") or data.get("error") or f"Cổng TXNG Quốc gia trả lỗi (HTTP {resp.status_code})")
    return data


def log_sync(db: Session, *, service: str, entity_type: str, entity_id: str, payload: dict,
            success: bool, trace_code: str = None, response: dict = None, error: str = None,
            user=None) -> TxngSyncLog:
    row = TxngSyncLog(
        service=service, entity_type=entity_type, entity_id=entity_id,
        request_payload=json.dumps(payload, ensure_ascii=False, default=str),
        success=success, trace_code=trace_code,
        response_body=json.dumps(response, ensure_ascii=False, default=str) if response is not None else None,
        error=error, created_by=getattr(user, "username", None),
    )
    db.add(row)
    db.commit()
    return row
