"""Điểm vào ứng dụng FastAPI (modular monolith)."""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime as _datetime
from datetime import timezone as _timezone

from fastapi import FastAPI, Request
from fastapi.encoders import ENCODERS_BY_TYPE
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import OperationalError

from .config import APP_NAME, CORS_ORIGINS, FRONTEND_DIR, HSTS, SITE_LABEL
from .database import init_db
from .errors import AmbiguousNodeError, DomainError, NotFoundError, PermissionError_, ServiceBusyError
from . import metrics_prom
from .logging_config import configure_logging, get_logger, request_id_var
from .ratelimit import check_rate_limit
from .routers import (
    ai,
    audit,
    auth,
    batches,
    batch_pipeline,
    brewing,
    cip,
    dispense,
    downtime,
    energy,
    formula,
    gateway,
    historian,
    import_explorer,
    isa88,
    jobs,
    label,
    lines,
    maintenance,
    master,
    materials,
    oee_rcfa,
    packaging,
    param_catalog,
    pending_tasks,
    performance,
    process,
    quality,
    quality_adv,
    recipes,
    reports,
    scan,
    schedule,
    traceability,
    warehouse,
    wms,
    workorders,
)

configure_logging()
log = get_logger("mes.http")


def _encode_utc_datetime(dt: _datetime) -> str:
    """Mọi timestamp lưu trong hệ thống là UTC (common.utcnow, tài liệu §8.3), nhưng SQLite
    làm mất tzinfo khi đọc lại (không có kiểu datetime có múi giờ thật) — datetime trả về từ
    ORM là "naive" dù giá trị thực chất là UTC. Serialize thẳng (isoformat không có hậu tố
    offset/Z) khiến frontend (new Date(...)) hiểu nhầm là giờ local của trình duyệt thay vì
    UTC, làm lệch giờ hiển thị đúng bằng độ lệch múi giờ (VD lệch 7 tiếng ở VN — đây là
    nguyên nhân "thời gian trên web không đúng"). Gắn lại tzinfo=UTC trước khi serialize để
    mọi client tự quy đổi đúng về giờ địa phương của họ."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_timezone.utc)
    return dt.isoformat()


ENCODERS_BY_TYPE[_datetime] = _encode_utc_datetime


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    get_logger("mes").info("MES khởi động — %s", APP_NAME)
    # Tác vụ nền ghi log từng bước hệ nấu (nồi gạo + 2 dây nấu) theo oder/batch/year, phục vụ
    # báo cáo "mỗi nồi chạy hết bao nhiêu phút" — yêu cầu người dùng 2026-11-01. Chỉ 1 instance
    # trong tiến trình này (xem cảnh báo multi-worker ở services/brewhouse_log.py). Dùng bản có
    # giám sát/tự khởi động lại (run_poll_loop_supervised) thay vì gọi thẳng poll_loop() — sự cố
    # 2026-11-02: tác vụ chết âm thầm lúc 05:43, mất log hơn 2 tiếng không ai biết cho tới khi
    # đối chiếu thủ công với Realtime.
    from .services.brewhouse_log import run_poll_loop_supervised
    brewhouse_log_task = asyncio.create_task(run_poll_loop_supervised())
    # Tác vụ nền ghi log trạng thái máy chiết 30K (1=đang chiết, 2=đang CIP) — yêu cầu người dùng
    # 2026-11-13, mirror y hệt lý do dùng bản có giám sát/tự khởi động lại ở trên (xem
    # services/filling_log.py).
    from .services.filling_log import run_poll_loop_supervised as run_filling_log_supervised
    filling_log_task = asyncio.create_task(run_filling_log_supervised())
    yield
    brewhouse_log_task.cancel()
    filling_log_task.cancel()
    try:
        await brewhouse_log_task
    except asyncio.CancelledError:
        pass
    try:
        await filling_log_task
    except asyncio.CancelledError:
        pass


app = FastAPI(
    title=APP_NAME,
    version="0.1.0-mvp",
    lifespan=lifespan,
    description=(
        "MES Bia Hạ Long - Nhà Máy Đông Mai — Hệ thống điều hành sản xuất "
        "(Order → Batch → Recipe/version → QC hold/release → Genealogy → Audit)."
    ),
)


# CORS: chỉ bật khi cấu hình tường minh MES_CORS_ORIGINS (mặc định same-origin → tắt).
if CORS_ORIGINS:
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_credentials=True,
                       allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def _observability(request: Request, call_next):
    """Gắn request-id, áp rate-limit, đo độ trễ + log mỗi request."""
    rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    token = request_id_var.set(rid)
    start = time.monotonic()
    try:
        blocked = check_rate_limit(request)   # 429 nếu vượt giới hạn
        if blocked is not None:
            log.warning("rate_limited %s %s", request.method, request.url.path)
            blocked.headers["X-Request-ID"] = rid
            return blocked
        resp = await call_next(request)
        dur = (time.monotonic() - start) * 1000
        resp.headers["X-Request-ID"] = rid
        # Security headers (an toàn mặc định cho trình duyệt).
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        if HSTS:
            resp.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000; includeSubDomains")
        # Metrics: dùng route template (vd /api/batches/{batch_id}) để giới hạn cardinality.
        r = request.scope.get("route")
        route = getattr(r, "path", request.url.path)
        if route != "/metrics":
            metrics_prom.inc("mes_http_requests_total", method=request.method,
                             route=route, status=resp.status_code)
            metrics_prom.observe_duration(route, dur / 1000.0)
        if request.url.path.startswith("/api"):
            log.info("%s %s -> %s %.0fms", request.method, request.url.path,
                     resp.status_code, dur)
        return resp
    finally:
        request_id_var.reset(token)


# ---- Ánh xạ lỗi nghiệp vụ sang HTTP ----
@app.exception_handler(NotFoundError)
async def _not_found(_: Request, exc: NotFoundError):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(DomainError)
async def _domain(_: Request, exc: DomainError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(PermissionError_)
async def _perm(_: Request, exc: PermissionError_):
    return JSONResponse(status_code=403, content={"detail": str(exc)})


@app.exception_handler(AmbiguousNodeError)
async def _ambiguous_node(_: Request, exc: AmbiguousNodeError):
    return JSONResponse(status_code=409,
                        content={"detail": str(exc), "ambiguous": True, "candidates": exc.candidates})


@app.exception_handler(ServiceBusyError)
async def _service_busy(_: Request, exc: ServiceBusyError):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(OperationalError)
async def _db_operational_error(_: Request, exc: OperationalError):
    """OperationalError (SQLAlchemy) = lỗi TẦNG CSDL không phải lỗi lập trình — đúng loại lỗi
    sinh ra khi câu lệnh bị huỷ do timeout/khoá bận (xem database.py::_attach_mssql_timeouts,
    sự cố production 2026-12-06/12). KHÔNG để lộ 500 trần — client nên thử lại sau vài giây,
    không phải 1 lỗi hệ thống cần báo lập trình viên."""
    return JSONResponse(status_code=503, content={
        "detail": "CSDL đang bận hoặc câu lệnh bị khoá quá lâu, vui lòng thử lại sau vài giây."})


# ---- Routers ----
for r in (auth, master, workorders, recipes, formula, batches, materials, dispense, quality,
          quality_adv, traceability, performance, downtime, warehouse, energy, maintenance,
          process, brewing, reports, historian, scan, schedule, ai, jobs, isa88, wms,
          label, lines, packaging, import_explorer, gateway, audit, cip, oee_rcfa, param_catalog,
          batch_pipeline, pending_tasks):
    app.include_router(r.router)


@app.get("/api/health", tags=["system"])
def health():
    """Health/readiness: kiểm tra kết nối DB + thông tin phiên bản (cho monitoring)."""
    from sqlalchemy import text
    from .common import utcnow
    from .database import engine
    db_ok, dialect = True, engine.dialect.name
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as e:  # noqa: BLE001 — health không được ném; nhưng PHẢI log
        db_ok = False
        log.error("health DB check failed: %s", e, exc_info=True)
    return {"status": "ok" if db_ok else "degraded", "app": APP_NAME, "site_label": SITE_LABEL,
            "version": "0.1.0-mvp", "db": {"ok": db_ok, "dialect": dialect}, "time": utcnow().isoformat()}


@app.get("/metrics", tags=["system"])
def metrics():
    """Số liệu Prometheus (text exposition). Cập nhật gauge audit-chain khi scrape."""
    from fastapi.responses import PlainTextResponse
    from .audit import verify_chain
    from .database import SessionLocal
    db = SessionLocal()
    try:
        vc = verify_chain(db)
        metrics_prom.set_gauge("mes_audit_chain_intact", 1 if vc.get("intact") else 0)
        metrics_prom.set_gauge("mes_audit_entries", vc.get("count", 0))
    except Exception as e:  # noqa: BLE001
        log.error("metrics audit gauge failed: %s", e)
    finally:
        db.close()
    return PlainTextResponse(metrics_prom.render(), media_type="text/plain; version=0.0.4")


# ---- Frontend tĩnh (đặt cuối để không che /api) ----
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
