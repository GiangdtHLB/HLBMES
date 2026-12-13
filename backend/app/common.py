"""Tiện ích dùng chung: thời gian UTC, sinh ID, enum trạng thái."""

import uuid
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    """Mọi timestamp lưu ở UTC (tài liệu §8.3)."""
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """DateTime(timezone=True) nhưng LUÔN trả về datetime có tzinfo=UTC khi đọc từ CSDL.

    SQLite không có kiểu datetime giữ được offset thật — DateTime(timezone=True) trên SQLite
    vẫn đọc ra datetime "naive" dù giá trị ghi vào luôn là UTC (qua utcnow() ở trên). Nếu để
    naive, khi serialize ra JSON (FastAPI/Pydantic) sẽ KHÔNG có hậu tố +00:00/Z, khiến trình
    duyệt (new Date(...)) hiểu nhầm là giờ local của máy client thay vì UTC — toàn bộ thời
    gian hiển thị trên web bị lệch đúng bằng độ lệch múi giờ của người dùng (VD lệch 7 tiếng
    ở VN). Gắn lại tzinfo=UTC ngay tại tầng đọc CSDL để mọi nơi phía trên (API response, ORM,
    logic Python) luôn thấy datetime aware và tự quy đổi đúng."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


def new_id() -> str:
    """UUID dạng chuỗi làm khóa nội bộ bất biến (tài liệu Phụ lục C)."""
    return str(uuid.uuid4())


# SQL Server giới hạn 2100 THAM SỐ BIND cho 1 câu lệnh; `col.in_([...])` sinh 1 tham số mỗi phần
# tử nên danh sách dài làm vỡ câu lệnh với lỗi khó đoán "07002 COUNT field incorrect" (đã gặp
# 2026-10 ở màn Kho TP). Chừa chỗ cho các tham số khác trong cùng câu lệnh.
IN_CHUNK = 900


def execute_in_chunks(db, stmt_for, values, scalars: bool = False) -> list:
    """Chạy `stmt_for(chunk)` theo từng mẻ ≤ IN_CHUNK phần tử rồi gộp kết quả — dùng cho MỌI
    `col.in_(...)` mà độ dài danh sách do DỮ LIỆU quyết định (số mẻ, số lô, số scope QC…) chứ
    không do người dùng chọn tay.

    Vì sao phải chủ động: SQLite không có giới hạn này nên test ở môi trường phát triển luôn
    xanh; lỗi chỉ nổ trên SQL Server, và chỉ khi dữ liệu đã tích đủ lớn — tức là nổ vào lúc hệ
    thống đang chạy thật, trên màn hình dùng hàng ngày, chứ không phải lúc vừa deploy.

    `scalars=True` khi SELECT nguyên entity (ORM), False khi SELECT nhiều cột (trả về tuple)."""
    out: list = []
    vals = list(values)
    for i in range(0, len(vals), IN_CHUNK):
        res = db.execute(stmt_for(vals[i:i + IN_CHUNK]))
        out.extend(res.scalars().all() if scalars else res.all())
    return out


def lock_for_update(stmt, model):
    """SELECT ... khoá đúng 1 hàng thật trước khi đọc-sửa-ghi, an toàn trên CẢ 3 dialect
    (sqlite/postgresql/mssql) — dùng cho MỌI chỗ chặn 2 request cùng duyệt/sửa 1 dòng
    (double-submit, bấm lại khi request trước đang chậm).

    `with_for_update()` MỘT MÌNH là đủ cho postgresql (biên dịch `FOR UPDATE`) và vô hại trên
    sqlite (không đổi gì — sqlite khoá cả file), NHƯNG trên SQL Server, SQLAlchemy KHÔNG tự
    thêm hint khoá hàng nào cho dialect này — `with_for_update()` biên dịch ra một SELECT
    hoàn toàn bình thường, KHÔNG khoá gì cả. Đây chính là nguyên nhân lỗi "Duyệt nhập kho TP"
    chạy trùng sinh pallet "ma" gây sự cố production 2026-12-12 (release_pack_lot_allocation
    dựa độc lập vào with_for_update() để chặn duyệt trùng, tưởng đã khoá nhưng trên MSSQL thì
    không). Phải tự thêm table hint `WITH (UPDLOCK, ROWLOCK)` qua with_hint(..., dialect_name=
    "mssql") — SQLAlchemy chỉ áp dụng hint này khi compile cho đúng dialect "mssql", hoàn toàn
    không ảnh hưởng sqlite/postgresql."""
    # populate_existing=True: BẮT BUỘC. Hầu hết chỗ gọi đã nạp đối tượng này vào session TRƯỚC
    # khi khoá (db.get/get_pack_lot... để check sớm). Không có cờ này, SQLAlchemy trả lại ĐÚNG
    # đối tượng cũ trong identity map mà KHÔNG ghi đè thuộc tính bằng dữ liệu vừa đọc dưới khoá
    # -> request thứ 2 chờ khoá xong vẫn thấy giá trị CŨ (vd released=False) và làm lại lần nữa.
    # Gate MSSQL 2026-12-13: test_release_row_concurrent_double_submit_creates_pallets_only_once
    # FAIL [200, 200] khi thiếu cờ này, PASS khi có. (SessionLocal autoflush=False: đừng sửa
    # đối tượng rồi mới khoá — thay đổi chưa flush sẽ bị ghi đè bởi dữ liệu đọc lại.)
    return (stmt.with_for_update()
            .with_hint(model, "WITH (UPDLOCK, ROWLOCK)", "mssql")
            .execution_options(populate_existing=True))


def resolve_years(years):
    """Chuẩn hoá tham số lọc năm cho các list-endpoint mã/số hiệu theo năm (mã nấu, lệnh
    nấu, lô lên men, lệnh lọc, mã lọc, mã chiết) — cho phép chọn 1 năm hoặc 2 năm LIÊN TIẾP.
    Trả về None (KHÔNG lọc) khi không truyền gì — dùng cho các nơi cần dữ liệu MỌI năm (VD
    services/dashboard.py::production_summary đếm tổng toàn hệ thống). Router của 6 màn hình
    "Thông tin nấu/lên men/lọc/chiết, Lệnh nấu, Lệnh lọc" tự áp mặc định năm hiện tại khi
    người dùng chưa chọn năm nào (xem routers/brewing.py) — KHÔNG áp mặc định ở đây để không
    làm sai lệch các nơi gọi nội bộ cần toàn bộ lịch sử. Raise ValueError (router bọc lại
    thành DomainError) nếu truyền 2 năm không liên tiếp hoặc quá 2 năm."""
    if not years:
        return None
    years = sorted(set(int(y) for y in years))
    if len(years) > 2:
        raise ValueError("Chỉ được chọn tối đa 2 năm liên tiếp.")
    if len(years) == 2 and years[1] - years[0] != 1:
        raise ValueError("2 năm được chọn phải liên tiếp nhau.")
    return years


class BatchState(str, Enum):
    """State machine thực thi mẻ (tài liệu §7.1)."""

    PLANNED = "planned"
    READY = "ready"
    RUNNING = "running"
    HELD = "held"
    COMPLETED = "completed"
    CLOSED = "closed"
    CANCELLED = "cancelled"


# Chuyển trạng thái hợp lệ cho BatchExecution.
BATCH_TRANSITIONS: dict[BatchState, set[BatchState]] = {
    BatchState.PLANNED: {BatchState.READY, BatchState.CANCELLED},
    BatchState.READY: {BatchState.RUNNING, BatchState.CANCELLED},
    BatchState.RUNNING: {BatchState.HELD, BatchState.COMPLETED, BatchState.CANCELLED},
    BatchState.HELD: {BatchState.RUNNING, BatchState.CANCELLED},
    BatchState.COMPLETED: {BatchState.CLOSED},
    BatchState.CLOSED: set(),
    BatchState.CANCELLED: set(),
}


class WorkOrderState(str, Enum):
    """Vòng đời lệnh sản xuất (work order) trên xưởng (tài liệu §7.1)."""

    PLANNED = "planned"          # đã lập kế hoạch, chưa phát hành
    RELEASED = "released"        # đã phát hành xuống xưởng
    IN_PROGRESS = "in_progress"  # đã dispatch (tạo mẻ), đang chạy
    COMPLETED = "completed"      # đã hoàn thành sản lượng
    CLOSED = "closed"            # đã chốt hồ sơ
    CANCELLED = "cancelled"


WORKORDER_TRANSITIONS: dict[WorkOrderState, set[WorkOrderState]] = {
    WorkOrderState.PLANNED: {WorkOrderState.RELEASED, WorkOrderState.CANCELLED},
    WorkOrderState.RELEASED: {WorkOrderState.IN_PROGRESS, WorkOrderState.CANCELLED},
    WorkOrderState.IN_PROGRESS: {WorkOrderState.COMPLETED, WorkOrderState.CANCELLED},
    WorkOrderState.COMPLETED: {WorkOrderState.CLOSED},
    WorkOrderState.CLOSED: set(),
    WorkOrderState.CANCELLED: set(),
}


class RecipeState(str, Enum):
    """Vòng đời recipe version (tài liệu §7.2)."""

    DRAFT = "draft"
    REVIEW = "review"
    APPROVED = "approved"
    EFFECTIVE = "effective"
    SUSPENDED = "suspended"   # tạm ngưng (có thể kích hoạt lại) — khác OBSOLETE (loại bỏ vĩnh viễn)
    OBSOLETE = "obsolete"


RECIPE_TRANSITIONS: dict[RecipeState, set[RecipeState]] = {
    RecipeState.DRAFT: {RecipeState.REVIEW},
    RecipeState.REVIEW: {RecipeState.APPROVED, RecipeState.DRAFT},
    RecipeState.APPROVED: {RecipeState.EFFECTIVE, RecipeState.OBSOLETE},
    RecipeState.EFFECTIVE: {RecipeState.SUSPENDED, RecipeState.OBSOLETE},
    RecipeState.SUSPENDED: {RecipeState.EFFECTIVE, RecipeState.OBSOLETE},
    RecipeState.OBSOLETE: set(),
}


class QualityStatus(str, Enum):
    """Trạng thái chất lượng/hold-release của mẻ hoặc lô (tài liệu §7.5)."""

    PENDING = "pending"   # chưa đánh giá
    ON_HOLD = "on_hold"   # đang giữ, không được tiêu thụ
    RELEASED = "released"  # đã release, được dùng/đóng gói
    REJECTED = "rejected"  # loại bỏ


class ResultStatus(str, Enum):
    PENDING = "pending"
    PASS = "pass"
    FAIL = "fail"
    INVALID = "invalid"


class DeviationState(str, Enum):
    """Workflow deviation (tài liệu §7.5)."""

    OPEN = "open"
    TRIAGE = "triage"
    INVESTIGATION = "investigation"
    DISPOSITION = "disposition"
    APPROVAL = "approval"
    CLOSED = "closed"


DEVIATION_TRANSITIONS: dict[DeviationState, set[DeviationState]] = {
    DeviationState.OPEN: {DeviationState.TRIAGE},
    DeviationState.TRIAGE: {DeviationState.INVESTIGATION},
    DeviationState.INVESTIGATION: {DeviationState.DISPOSITION},
    DeviationState.DISPOSITION: {DeviationState.APPROVAL},
    DeviationState.APPROVAL: {DeviationState.CLOSED},
    DeviationState.CLOSED: set(),
}


class LotStatus(str, Enum):
    AVAILABLE = "available"
    CONSUMED = "consumed"
    ON_HOLD = "on_hold"
    RELEASED = "released"
    SCRAPPED = "scrapped"


class GenealogyRelation(str, Enum):
    CONSUME = "consume"   # lot -> batch (nguyên liệu vào mẻ)
    PRODUCE = "produce"   # batch -> lot (mẻ tạo ra lô)
    SPLIT = "split"
    MERGE = "merge"
    TRANSFER = "transfer"


class PhaseState(str, Enum):
    """Trạng thái phase theo ISA-88 (rút gọn cho thực thi mẻ)."""

    IDLE = "idle"          # chưa chạy
    RUNNING = "running"
    HELD = "held"
    COMPLETE = "complete"
    ABORTED = "aborted"


# Chuyển trạng thái phase hợp lệ (ISA-88 procedural).
PHASE_TRANSITIONS: dict = {
    PhaseState.IDLE: {PhaseState.RUNNING},
    PhaseState.RUNNING: {PhaseState.HELD, PhaseState.COMPLETE, PhaseState.ABORTED},
    PhaseState.HELD: {PhaseState.RUNNING, PhaseState.ABORTED},
    PhaseState.COMPLETE: set(),
    PhaseState.ABORTED: set(),
}


class Role(str, Enum):
    """Vai trò tối thiểu để minh hoạ RBAC + SoD (tài liệu §7.8, §10.2)."""

    OPERATOR = "operator"
    SUPERVISOR = "supervisor"
    QA = "qa"
    ENGINEER = "engineer"   # soạn/duyệt recipe
    ADMIN = "admin"
