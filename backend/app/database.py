"""Khởi tạo SQLAlchemy engine/session. ACID transaction cho dữ liệu nghiệp vụ
(tài liệu §8.1). Dùng session-per-request qua dependency get_db()."""

import logging
import os
from collections.abc import Generator

from fastapi import Header
from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import DB_MAX_OVERFLOW, DB_POOL_SIZE, DATABASE_URL

# Sự cố production 2026-12-06/12: 1 câu lệnh bị khoá (giao dịch release dài giữ khoá hàng/bảng)
# treo VÔ HẠN vì trước đây chỉ có timeout ĐĂNG NHẬP, không có timeout CHO TỪNG CÂU LỆNH — mỗi
# request bị chặn giữ luôn 1 luồng xử lý, dồn dần tới khi cạn hết luồng thì HTTP ngừng phục vụ.
# 2 biến dưới env-configurable vì báo cáo nặng có thể cần dài hơn (rà các endpoint report trước
# khi đổi giá trị mặc định).
MSSQL_QUERY_TIMEOUT_S = int(os.environ.get("MES_MSSQL_QUERY_TIMEOUT_S", "60"))
MSSQL_LOCK_TIMEOUT_MS = int(os.environ.get("MES_MSSQL_LOCK_TIMEOUT_MS", "20000"))


def _configure_mssql_connection(dbapi_conn) -> None:
    """Chạy trên MỖI connection pyodbc mới mở tới SQL Server — tách riêng khỏi
    _attach_mssql_timeouts() để test được trực tiếp bằng 1 đối tượng giả (không cần engine/
    connection pyodbc thật).

    - `dbapi_conn.timeout` (mặc định 0 = không bao giờ timeout): huỷ câu lệnh nếu CHẠY quá
      QUERY_TIMEOUT_S giây — bắt lỗi "treo" nói chung (vd quét bảng lớn không index).
    - `SET LOCK_TIMEOUT` (SQL Server): huỷ câu lệnh nếu phải CHỜ khoá hàng/bảng của giao dịch
      khác quá LOCK_TIMEOUT_MS mili-giây (lỗi 1222) — bắt ĐÚNG kịch bản gây sự cố production
      2026-12-06/12: release dài giữ khoá wms_case/audit_log/batch_filter_lot, request sau xếp
      hàng vô hạn."""
    dbapi_conn.timeout = MSSQL_QUERY_TIMEOUT_S
    cur = dbapi_conn.cursor()
    cur.execute(f"SET LOCK_TIMEOUT {MSSQL_LOCK_TIMEOUT_MS}")
    cur.close()


def _attach_mssql_timeouts(eng) -> None:
    """Gắn timeout tầng CÂU LỆNH cho engine SQL Server (no-op cho sqlite/postgresql — 2 dialect
    này không có khái niệm pyodbc query timeout/LOCK_TIMEOUT kiểu MSSQL).

    Sự cố production 2026-12-06/12: 1 câu lệnh bị khoá treo VÔ HẠN vì trước đây chỉ có timeout
    ĐĂNG NHẬP, không có timeout CHO TỪNG CÂU LỆNH — mỗi request bị chặn giữ luôn 1 luồng xử lý,
    dồn dần tới khi cạn hết luồng thì HTTP ngừng phục vụ.

    Poller brewhouse_log/filling_log dùng engine SCADA RIÊNG (tự mở connection qua
    SqlConnection, không qua engine chính ở đây) nên KHÔNG bị ảnh hưởng bởi 2 timeout này."""
    if eng.dialect.name != "mssql":
        return

    @event.listens_for(eng, "connect")
    def _on_connect(dbapi_conn, _record):
        _configure_mssql_connection(dbapi_conn)


def _engine_kwargs(url: str) -> dict:
    """Tham số engine theo loại CSDL.

    - SQLite (dev/test): check_same_thread=False cho uvicorn đa luồng.
    - Postgres / Microsoft SQL Server (prod): pool bền — pre_ping chống kết nối
      chết, recycle định kỳ, pool_size/overflow theo số worker.
    - SQL Server (pyodbc): fast_executemany=True — dùng executemany thật của ODBC driver thay vì
      gửi từng INSERT/UPDATE riêng lẻ khi SQLAlchemy phát hiện executemany (bulk insert nhiều
      dòng cùng lúc); phòng khi vẫn còn chỗ tạo nhiều dòng trong 1 lần (VD migration dữ liệu,
      import hàng loạt) — không ảnh hưởng luồng ghi 1-dòng bình thường đã được tối ưu ở tầng
      service (xem docs/WMS-LOT-LEVEL-REDESIGN.md).
    """
    kw: dict = {"future": True}
    if url.startswith("sqlite"):
        kw["connect_args"] = {"check_same_thread": False}
    else:
        kw["pool_pre_ping"] = True
        kw["pool_recycle"] = 1800
        kw["pool_size"] = DB_POOL_SIZE
        kw["max_overflow"] = DB_MAX_OVERFLOW
        # SQL Server (pyodbc): cô lập snapshot tốt hơn cho đọc đồng thời nếu DB bật READ_COMMITTED_SNAPSHOT.
        if url.startswith("mssql"):
            kw["fast_executemany"] = True
    return kw


engine = create_engine(DATABASE_URL, **_engine_kwargs(DATABASE_URL))
_attach_mssql_timeouts(engine)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


class Base(DeclarativeBase):
    """Base cho mọi ORM model."""


def get_identity_db() -> Generator[Session, None, None]:
    """Luôn dùng database MẶC ĐỊNH (nơi lưu tài khoản/phiên đăng nhập, bảng app_user/
    user_session/role_template) — KHÔNG BAO GIỜ đổi theo nhà máy đang chọn trong phiên
    (xem site_registry.py). Tài khoản dùng chung cho mọi nhà máy, không nhân bản sang
    database từng nhà máy (Cách B — tách hẳn, không đồng bộ — xác nhận người dùng
    2026-12-12), nên mọi thao tác đọc/ghi tài khoản PHẢI qua đây, không qua get_db().
    Dùng cho routers/auth.py và chỗ xác thực lại mật khẩu khi ký điện tử (services/ebr.py,
    services/recipes.py)."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def sessionmaker_for_site(site_id: str | None):
    """Cho 1 site_id (đã biết sẵn, VD User.site_id — xem security.py) -> đúng sessionmaker của
    nhà máy đó. None / không đa nhà máy / không tìm thấy -> fallback SessionLocal mặc định (AN
    TOÀN, vì khi chỉ có 1 nhà máy thì không có database nào khác để trỏ nhầm sang).

    Tách riêng khỏi _site_sessionmaker_for_request() để dùng được cho code KHÔNG có request
    header (worker nền services/jobs.py, generator stream services/conversations.py) — những
    chỗ này phải tự chụp lại site_id của người dùng lúc submit/mở stream rồi truyền vào đây,
    thay vì tự ý mở SessionLocal() mặc định (sẽ luôn trỏ nhầm về nhà máy mặc định nếu người
    dùng đang chọn nhà máy khác — lỗi thật đã xác nhận 2026-12-12)."""
    if not site_id:
        return SessionLocal
    from . import site_registry
    if not site_registry.is_multi_site():
        return SessionLocal
    entry = site_registry.get_site(site_id)
    return entry.sessionmaker if entry else SessionLocal


def _site_sessionmaker_for_request(authorization: str):
    """Tra site_id của phiên đăng nhập hiện tại (qua token) để chọn đúng sessionmaker của
    nhà máy đó. Không có đa nhà máy, không có token, hoặc phiên chưa chọn nhà máy -> fallback
    về SessionLocal mặc định (hành vi y hệt trước khi có tính năng đa nhà máy — AN TOÀN, vì
    khi chỉ có 1 nhà máy thì không có database nào khác để trỏ nhầm sang)."""
    from . import site_registry
    if not site_registry.is_multi_site():
        return SessionLocal
    if not authorization.startswith("Bearer "):
        return SessionLocal
    token = authorization[7:]
    from .models.auth import UserSession
    idb = SessionLocal()
    try:
        sess = idb.get(UserSession, token)
    finally:
        idb.close()
    site_id = getattr(sess, "site_id", None) if sess else None
    return sessionmaker_for_site(site_id)


def get_db(authorization: str = Header(default="")) -> Generator[Session, None, None]:
    """Phiên làm việc NGHIỆP VỤ (mẻ nấu, kho, công thức, chất lượng...) — tự động trỏ vào
    đúng database của nhà máy phiên đăng nhập hiện tại đang chọn (xem site_registry.py +
    routers/auth.py::select_site). KHÔNG dùng cho tài khoản/đăng nhập (xem get_identity_db
    ở trên) vì app_user/user_session chỉ tồn tại ở database mặc định, không nhân bản sang
    từng nhà máy."""
    maker = _site_sessionmaker_for_request(authorization)
    db = maker()
    try:
        yield db
    finally:
        db.close()


def init_db(force: bool = False) -> None:
    """Tạo bảng nếu chưa có.

    SQLite (dev/test) luôn tự tạo cho tiện — áp dụng cho CẢ database mặc định lẫn mọi nhà máy
    khác đã khai qua MES_SITES (tiện demo/test đa nhà máy bằng SQLite, không cần alembic).
    Postgres / SQL Server CHỈ tạo khi MES_AUTO_CREATE=1 (hoặc force=True) — production dùng
    `alembic upgrade head` làm nguồn schema duy nhất (chạy riêng cho TỪNG database nhà máy),
    tránh lệch schema giữa create_all và migration.
    """
    from . import models  # noqa: F401  đảm bảo model đã được import/đăng ký
    from .config import AUTO_CREATE

    if force or AUTO_CREATE or DATABASE_URL.startswith("sqlite"):
        Base.metadata.create_all(bind=engine)

    from . import site_registry
    for entry in site_registry.registry().values():
        if entry.engine is engine:
            continue
        url = str(entry.engine.url)
        if force or AUTO_CREATE or url.startswith("sqlite"):
            Base.metadata.create_all(bind=entry.engine)

    # Liên kết "Nhà máy khác" là tiện ích, KHÔNG được làm app không khởi động nổi: nếu 1 nhà máy
    # phụ (MES_SITES) tạm không kết nối được / chưa chạy alembic tới head (VD cột site_code chưa
    # có) / đổi mật khẩu SQL, lỗi ở đây trước đây làm lifespan nổ -> CẢ app (kể cả Đông Mai) chết.
    # Ghi log rồi chạy tiếp; lần khởi động sau sẽ tự liên kết lại (idempotent).
    try:
        _ensure_cross_site_factory_locations()
    except Exception:  # noqa: BLE001
        logging.getLogger("mes.sites").exception(
            "Không liên kết được 'Nhà máy khác' giữa các nhà máy lúc khởi động — bỏ qua, app vẫn chạy.")


def _ensure_cross_site_factory_locations() -> None:
    """Khi đa nhà máy (MES_SITES), mỗi nhà máy phải tự thấy (các) nhà máy KIA sẵn trong danh
    mục "Nhà máy khác" — không bắt Admin tự tạo tay mỗi bên (yêu cầu người dùng 2026-12-13:
    "nhà máy mặc định phải là nhà máy đông mai, còn bên nhà máy đông mai thì là nhà máy Hạ
    Long"). Chạy mỗi lần khởi động app, idempotent:

    - Đã có 1 dòng factory_location với đúng site_code của nhà máy kia → bỏ qua (đã liên kết).
    - Chưa có, nhưng có 1 dòng CŨ cùng tên (không phân biệt hoa/thường) và site_code còn trống
      → chỉ gắn thêm site_code vào dòng đó (giữ nguyên code/địa chỉ/liên hệ Admin đã tự nhập),
      ví dụ dòng "NMHL — Nhà máy Hạ Long" tạo trước khi có tính năng này.
    - Không khớp gì → tạo dòng mới.
    """
    from sqlalchemy import select

    from . import site_registry
    from .common import new_id
    from .models.warehouse import FactoryLocation

    reg = site_registry.registry()
    if len(reg) < 2:
        return
    for a_code, a_entry in reg.items():
        session = a_entry.sessionmaker()
        try:
            changed = False
            rows = list(session.execute(select(FactoryLocation)).scalars())
            for b_code, b_entry in reg.items():
                if b_code == a_code:
                    continue
                if any(r.site_code == b_code for r in rows):
                    continue
                target_name = (b_entry.label or "").strip().lower()
                candidate = next(
                    (r for r in rows if not r.site_code and (r.name or "").strip().lower() == target_name),
                    None) if target_name else None
                if candidate:
                    candidate.site_code = b_code
                else:
                    session.add(FactoryLocation(factory_id=new_id(), code=b_code.upper(),
                                                name=b_entry.label, site_code=b_code, active=True))
                changed = True
            if changed:
                session.commit()
        finally:
            session.close()
