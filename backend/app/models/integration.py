"""Cổng tích hợp: API key cho phần mềm ngoài + webhook đăng ký nhận sự kiện.

Tài liệu §9.3: hợp đồng API có version, idempotency, phân loại; §9.1: business
event bất biến cho consumer. Đây là nền tảng để kết nối ERP/WMS/BI và AI agent.
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, Integer, Unicode, UnicodeText
from sqlalchemy.orm import Mapped, mapped_column

from ..common import UTCDateTime, new_id, utcnow
from ..database import Base


class ApiKey(Base):
    __tablename__ = "api_key"

    key_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(Unicode(255))                  # tên hệ thống dùng key
    token: Mapped[str] = mapped_column(Unicode(128), unique=True, index=True)
    scopes: Mapped[str] = mapped_column(Unicode(255), default="read")  # "read" | "read,write"
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    call_count: Mapped[int] = mapped_column(Integer, default=0)


class Webhook(Base):
    __tablename__ = "webhook"

    webhook_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    target_url: Mapped[str] = mapped_column(Unicode(512))
    event_types: Mapped[str] = mapped_column(Unicode(255), default="*")  # csv hoặc *
    secret: Mapped[Optional[str]] = mapped_column(Unicode(128), nullable=True)  # ký HMAC (mô phỏng)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    delivered_count: Mapped[int] = mapped_column(Integer, default=0)


class SqlConnection(Base):
    """Khai báo kết nối tới 1 CSDL SQL bên ngoài (đã mở port) — bước đầu để sau này dùng
    làm nguồn dữ liệu tích hợp (VD nạp vào Import Mapping Explorer). Hiện chỉ hỗ trợ
    SQL Server (driver='mssql', qua pyodbc đã có sẵn trong hệ thống — xem services/
    integration_connection.py). Mật khẩu lưu thô (hệ thống nội bộ, on-prem) — API
    KHÔNG BAO GIỜ trả lại giá trị mật khẩu, chỉ trả cờ password_set."""
    __tablename__ = "sql_connection"

    connection_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(Unicode(255))
    driver: Mapped[str] = mapped_column(Unicode(64), default="mssql")
    host: Mapped[str] = mapped_column(Unicode(255))
    port: Mapped[int] = mapped_column(Integer, default=1433)
    database_name: Mapped[str] = mapped_column(Unicode(255))
    username: Mapped[str] = mapped_column(Unicode(255))
    password: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    extra_params: Mapped[Optional[str]] = mapped_column(Unicode(512), nullable=True)  # VD "Encrypt=yes&TrustServerCertificate=yes"
    # Module MES được chỉ định dùng kết nối này (VD "energy") — chỉ là gán/khai báo, CHƯA
    # thật sự truy vấn dữ liệu (đợi người dùng cung cấp bảng/query cụ thể cho từng module).
    purpose: Mapped[Optional[str]] = mapped_column(Unicode(64), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_tested_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    last_test_ok: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_test_message: Mapped[Optional[str]] = mapped_column(Unicode(512), nullable=True)


class TxngConfig(Base):
    """Cấu hình kết nối Cổng thông tin Truy xuất nguồn gốc sản phẩm, hàng hóa Quốc gia
    (quantri.truyxuatnguongoc.gov.vn) — mirror "TÀI LIỆU HƯỚNG DẪN KẾT NỐI, TÍCH HỢP, CHIA SẺ
    DỮ LIỆU..." bản 0.5 (2023, Trung tâm Mã số, Mã vạch Quốc gia). client_id/client_secret do
    Trung tâm cấp sau khi doanh nghiệp đăng ký kết nối (thủ tục hành chính, KHÔNG làm qua API
    được) — mục đích bảng này chỉ là lưu lại để module services/txng_client.py dùng xin token
    (OAuth2 client_credentials, mục 2.1 tài liệu). Chỉ 1 dòng duy nhất (singleton, id cố định
    "default") — yêu cầu người dùng 2026-12-04: phác thảo khung tích hợp, sẵn cắm khoá thật."""
    __tablename__ = "txng_config"

    config_id: Mapped[str] = mapped_column(Unicode(32), primary_key=True, default=lambda: "default")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    client_id: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    client_secret: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    # URL mặc định lấy thẳng từ tài liệu (mục II/2.1 + "{{api_url}}") — "gwdev" là gateway thử
    # nghiệm nêu trong tài liệu bản 0.5; đổi lại ở đây khi Trung tâm cấp URL môi trường chính
    # thức khác lúc đăng ký kết nối thật.
    sso_url: Mapped[str] = mapped_column(Unicode(255), default="https://sso.truyxuatnguongoc.gov.vn/connect/token")
    api_base_url: Mapped[str] = mapped_column(Unicode(255), default="https://quantri.truyxuatnguongoc.gov.vn/gwdev")
    updated_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class TxngSyncLog(Base):
    """Nhật ký mỗi lần gọi API đẩy dữ liệu lên Cổng TXNG Quốc gia (services/txng_sync.py) —
    phục vụ tra cứu/thử lại khi đã có Client Id/Secret thật, KHÔNG phải nghiệp vụ MES (không
    tham gia tồn kho/sản xuất). `entity_type`/`entity_id` trỏ về bản ghi MES gốc đã gửi (VD
    "brew_order"/<brew_order_id>). `trace_code`: id bản ghi Cổng TXNG trả về (trường `data`
    trong response — hầu hết API ở đây trả thẳng 1 chuỗi id, không phải object)."""
    __tablename__ = "txng_sync_log"

    log_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    service: Mapped[str] = mapped_column(Unicode(64))   # "lenh_san_xuat" | "che_bien_dong_goi" | "kho_tong"
    entity_type: Mapped[str] = mapped_column(Unicode(64))
    entity_id: Mapped[str] = mapped_column(Unicode(64))
    request_payload: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)   # JSON string
    success: Mapped[bool] = mapped_column(Boolean, default=False)
    trace_code: Mapped[Optional[str]] = mapped_column(Unicode(128), nullable=True)
    response_body: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)   # JSON string
    error: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
