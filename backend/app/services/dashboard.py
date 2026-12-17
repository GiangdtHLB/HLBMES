"""Tổng hợp số liệu cho Tổng quan (dashboard): lệnh nấu/lọc, mẻ nấu/lọc/chiết (thực thi
thật, không phải trạng thái ERP). Sản lượng chiết lon theo ngày+ca hiển thị trên
dashboard lấy trực tiếp từ báo cáo SCADA thật (services/filling_external.py) — không
tính lại ở đây."""
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import false, select, true
from sqlalchemy.orm import Session

from ..common import DeviationState, LotStatus, QualityStatus, ResultStatus, execute_in_chunks, utcnow
from ..errors import DomainError
from ..models.batches import BatchExecution
from ..models.batch_pipeline import (
    BatchFilterLot,
    BatchFilterLotBatch,
    BatchFilterLotBatchDraw,
    BatchFilterLotSource,
    BatchPackLot,
    BatchTank,
)
from ..models.lines import ProductionLine
from ..models.master import BeerType, FinishedProduct, Material, Product
from ..models.materials import MaterialLot
from ..models.quality import Deviation, QualityResult
from ..models.quality_ext import CAPA, QCParameter
from ..models.workorder import WorkOrder
from . import batch_pipeline as batch_pipeline_svc
from . import brew_order as brew_order_svc
from . import quality as quality_svc
from .filter_yield_report import LABEL as _YIELD_LABEL
from .filter_yield_report import classify_yield_l

# UI luôn hiển thị giờ theo múi VN (frontend fmt() dùng toLocaleString mặc định trình
# duyệt, Asia/Ho_Chi_Minh = UTC+7) — quy đổi trước khi lấy .date() để "hôm nay" ở dashboard
# khớp với ngày người dùng nhìn thấy trên các bảng khác, tránh lệch ngày quanh mốc
# 17h-24h UTC (0h-7h giờ VN).
VN_OFFSET = timedelta(hours=7)


def _local_date(dt):
    return (dt + VN_OFFSET).date() if dt else None


def _vn_day_start_utc(d) -> datetime:
    """Mốc 00:00 giờ VN của ngày `d` (date), quy đổi sang datetime UTC tz-aware — nghịch đảo của
    `_local_date` (dt + VN_OFFSET).date()). Dùng để nhận date_from/date_to dạng "yyyy-mm-dd" từ
    client (bộ lọc "Từ ngày - Đến ngày") mà KHÔNG vỡ lỗi naive/tz-aware khi so với `ended_at` đọc
    từ CSDL (xem cảnh báo cũ ở filter_production_report — lý do trước đây CHỈ nhận `days` int)."""
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc) - VN_OFFSET


def _order_counts(items: list, complete_key: str, executed_key: str) -> dict:
    total = len(items)
    complete = sum(1 for i in items if i[complete_key])
    executing = sum(1 for i in items if not i[complete_key] and i[executed_key])
    return {"total": total, "hoan_thanh": complete, "dang_thuc_hien": executing,
            "chua_thuc_hien": total - complete - executing}


def _batch_counts(rows: list, ended_attr: str = "ended_at") -> dict:
    """`ended_attr` cho phép mirror mốc "đã kết thúc" khác tên tuỳ model (BatchExecution dùng
    `end_at`, BatchFilterLotBatch dùng `ended_at`, BatchPackLot không có mốc kết thúc riêng nên
    dùng tạm `approved_at` — chỉ có giá trị khi KCS đã duyệt, cùng ý nghĩa "coi như xong việc",
    xem production_summary)."""
    total = len(rows)
    today = _local_date(utcnow())
    ended = lambda r: getattr(r, ended_attr, None)
    done = sum(1 for r in rows if ended(r) is not None)
    done_today = sum(1 for r in rows if ended(r) is not None and _local_date(ended(r)) == today)
    return {"total": total, "dang_thuc_hien": total - done, "hoan_thanh": done, "hoan_thanh_hom_nay": done_today}


def _count_in_month(items: list, date_getter, year: int, month: int) -> int:
    """Đếm số phần tử có mốc thời gian (`date_getter(item)`, quy đổi giờ VN) rơi vào ĐÚNG
    tháng/năm truyền vào — hàm lõi dùng chung bởi _count_this_month()/_count_last_month().
    `date_getter` nhận 1 phần tử, trả về datetime hoặc None (bỏ qua None — dữ liệu cũ thiếu
    mốc thời gian tương ứng)."""
    count = 0
    for it in items:
        d = date_getter(it)
        if d is None:
            continue
        ld = _local_date(d)
        if ld and ld.year == year and ld.month == month:
            count += 1
    return count


def _month_before(year: int, month: int) -> tuple:
    """Tháng/năm liền trước — xử lý lùi qua năm trước khi tháng hiện tại là tháng 1."""
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _count_this_month(items: list, date_getter) -> int:
    """"Trong tháng này" — yêu cầu người dùng 2026-11-11: "Tính ra số theo tháng trên dashboard
    nữa". Mốc dùng để tính riêng từng loại (không dùng chung 1 field vì mỗi loại lưu mốc "phát
    sinh" khác tên — xem production_summary())."""
    today = _local_date(utcnow())
    return _count_in_month(items, date_getter, today.year, today.month)


def _count_last_month(items: list, date_getter) -> int:
    """"Trong tháng trước" — bổ sung cùng ý nghĩa với _count_this_month() để so sánh 2 tháng
    liền kề ngay trên Dashboard (yêu cầu người dùng 2026-11-30: "thêm cho tôi, tháng trước/
    tháng này")."""
    today = _local_date(utcnow())
    y, m = _month_before(today.year, today.month)
    return _count_in_month(items, date_getter, y, m)


def _batch_tank_len_men_counts(db: Session) -> dict:
    """"Tank đang lên men" trên Dashboard — CHỈ tính tank còn ĐÚNG NGHĨA đang lên men (status
    "len_men" hoặc "cho_loc", xem services/batch_pipeline.py::_tank_status) — KHÁC
    available_tank_lines (dùng cho picker chọn tank gộp mẻ mới, "chiếm dụng" ở đó = còn tồn
    khác 0 bất kể đã lọc hay chưa, mục đích khác hẳn: không cho dùng lại tank chưa dọn sạch).
    Tank đã "loc_1_phan"/"da_loc_het"/"am" (đã bị rút dịch, dù còn tồn dở) đã CHUYỂN sang công
    đoạn Lọc rồi, không còn tính là "đang lên men" nữa (yêu cầu người dùng 2026-09-02: "tank
    đang lọc mà lại vẫn hiển thị đang lên men"). `dang_loc` (yêu cầu người dùng 2026-09-02: ghi
    chú thêm "số tank đang lọc") đếm riêng tank "loc_1_phan" (đang rút dịch dở dang) — KHÁC
    "trống" thật sự (đã rút hết/am, hoặc chưa từng gộp mẻ nào). `dang_nap` đếm tank status
    "dang_nau" (ÍT NHẤT 1 mẻ đã gộp vào THẬT SỰ bắt đầu nấu — running/held/completed/closed —
    nhưng CHƯA kết thúc hết cả tank, xem services/batch_pipeline.py::_tank_status dòng
    "dang_nau") — TRƯỚC ĐÂY hardcode = 0 dựa trên tiền đề sai (tưởng không có trạng thái "đang
    nạp dở dang" nào), khiến tank đang thật sự bị chiếm dụng bị đếm nhầm vào "trống" (audit
    2026-09-06, người dùng phát hiện qua dashboard thật). `dat_cho` (yêu cầu người dùng
    2026-09-06: "nếu 1 trong các mẻ sản xuất nấu ít nhất là running/Completed/closed thì được
    coi là đang điền dịch, nếu không đều ở trạng thái Planned") đếm riêng tank ĐÃ gộp mẻ nhưng
    TẤT CẢ mẻ còn "planned"/"ready" (chưa mẻ nào thật sự chạy) — tank đã bị "đặt chỗ" (không cho
    mẻ khác gộp vào nữa, xem _tank_lm_occupied) nhưng CHƯA có dịch nào chảy vào, khác cả "đang
    điền dịch" lẫn "trống" thật sự."""
    lines = db.execute(select(ProductionLine).where(
        ProductionLine.kind == "tank", ProductionLine.active == true())).scalars().all()
    tanks_by_code: dict[str, str] = {}
    # list_tanks_out (qua list_tanks) trả về theo created_at GIẢM DẦN (mới nhất trước) — 1 tank
    # vật lý có thể có NHIỀU dòng BatchTank qua nhiều đợt lên men khác nhau theo thời gian (đợt
    # cũ đã xong, đợt mới đang chạy). CHỈ giữ dòng ĐẦU TIÊN gặp cho mỗi mã tank (= dòng MỚI NHẤT,
    # đúng trạng thái HIỆN TẠI) — trước đây gán đè `=` ở MỌI dòng nên dòng CŨ xử lý sau lại ghi
    # đè lên dòng mới, kết quả cuối cùng là trạng thái của đợt CŨ NHẤT chứ không phải hiện tại
    # (bug thực tế 2026-10-13: dashboard báo "5 tank đang lên men" trong khi tra lại đúng theo
    # dòng mới nhất mỗi tank thì có tới 20 tank đang lên men — 17 tank đã lọc XONG từ đợt trước
    # bị hiểu nhầm trạng thái của đợt CŨ đó thay vì đợt MỚI đang chạy thật).
    for t in batch_pipeline_svc.list_tanks_out(db):
        if t["tank_lm"]:
            tanks_by_code.setdefault(t["tank_lm"], t["status"])
    total = len(lines)
    dang_su_dung = sum(1 for l in lines if tanks_by_code.get(l.code) in ("len_men", "cho_loc"))
    dang_loc = sum(1 for l in lines if tanks_by_code.get(l.code) == "loc_1_phan")
    dang_nap = sum(1 for l in lines if tanks_by_code.get(l.code) == "dang_nau")
    dat_cho = sum(1 for l in lines if tanks_by_code.get(l.code) == "planned")
    return {"total": total, "dang_su_dung": dang_su_dung, "dang_loc": dang_loc, "dang_nap": dang_nap,
            "dat_cho": dat_cho, "trong": total - dang_su_dung - dang_loc - dang_nap - dat_cho}


def production_summary(db: Session) -> dict:
    """Lệnh & mẻ sản xuất (yêu cầu người dùng 2026-09-02: toàn bộ 6 thẻ đổi sang lấy dữ liệu từ
    pipeline "Mẻ sản xuất" MỚI, không còn từ module Nấu-Lọc-Chiết cũ — TRỪ "Lệnh nấu" (BrewOrder)
    vốn đã là lớp ERP DÙNG CHUNG cho cả 2 pipeline (WorkOrder/BatchExecution mới VÀ BrewRecord/
    BrewBatch cũ đều có thể tạo dưới 1 BrewOrder), không phải "dữ liệu module cũ" cần thay).
    "Mẻ nấu"/"Mẻ lọc"/"Mẻ chiết" đều hiện TỔNG SỐ (cộng dồn cả lịch sử, không chỉ phần đang làm
    dở — yêu cầu người dùng 2026-09-02: "hiển thị tất cả số lượng ra, bên dưới có ghi chú rồi"),
    kèm ghi chú hoàn thành/đang thực hiện/chưa thực hiện ngay dưới số tổng (xem _batch_counts).
    Riêng "Tank đang lên men" (_batch_tank_len_men_counts) vẫn CHỈ tính tank còn đúng nghĩa đang
    lên men — khác hẳn ý nghĩa "tổng số mẻ", vì 1 tank vật lý chỉ có thể ở ĐÚNG 1 trạng thái tại
    1 thời điểm (không có "lịch sử" để cộng dồn như mẻ nấu/lọc/chiết — KHÔNG có "trong_thang").

    `trong_thang`/`thang_truoc`: số phát sinh trong THÁNG HIỆN TẠI / THÁNG LIỀN TRƯỚC (giờ VN,
    xem _count_this_month/_count_last_month) — yêu cầu người dùng 2026-11-11: "Tính ra số theo
    tháng trên dashboard nữa", bổ sung 2026-11-30: "thêm cho tôi, tháng trước/tháng này" (so
    sánh 2 tháng liền kề). Mốc dùng để tính riêng từng loại (không dùng chung 1 field vì mỗi
    loại lưu mốc "phát sinh" khác tên):
    - Lệnh nấu/Lệnh lọc: `created_at` (lúc lập lệnh).
    - Mẻ nấu: `start_at` (giờ bắt đầu nấu thật, mirror brew_volume_by_product dùng field này).
    - Mẻ lọc: `started_at` (giờ bắt đầu rút dịch THEO NGHIỆP VỤ), lùi về `created_at` nếu thiếu
      (dữ liệu cũ trước migration d2e4f6a8b1c3 chưa có started_at).
    - Mẻ chiết: `pack_date` (mốc bắt đầu chiết, mirror production_reports.py)."""
    brew_orders = brew_order_svc.list_orders(db)
    filter_orders = batch_pipeline_svc.list_filter_orders(db)
    batches = db.execute(select(BatchExecution)).scalars().all()
    filter_lot_batches = db.execute(select(BatchFilterLotBatch)).scalars().all()
    pack_lots = db.execute(select(BatchPackLot)).scalars().all()
    lenh_nau_date = lambda o: o["created_at"]
    lenh_loc_date = lambda o: o["created_at"]
    me_nau_date = lambda b: b.start_at
    me_loc_date = lambda b: b.started_at or b.created_at
    me_chiet_date = lambda p: p.pack_date
    return {
        "lenh_nau": {**_order_counts(brew_orders, "is_complete", "is_executed"),
                    "trong_thang": _count_this_month(brew_orders, lenh_nau_date),
                    "thang_truoc": _count_last_month(brew_orders, lenh_nau_date)},
        "lenh_loc": {**_order_counts(
            [{"is_complete": o["is_complete"], "is_executed": o["status"] != "planned"} for o in filter_orders],
            "is_complete", "is_executed"),
            "trong_thang": _count_this_month(filter_orders, lenh_loc_date),
            "thang_truoc": _count_last_month(filter_orders, lenh_loc_date)},
        "me_nau": {**_batch_counts(batches, ended_attr="end_at"),
                  "trong_thang": _count_this_month(batches, me_nau_date),
                  "thang_truoc": _count_last_month(batches, me_nau_date)},
        "me_loc": {**_batch_counts(filter_lot_batches, ended_attr="ended_at"),
                  "trong_thang": _count_this_month(filter_lot_batches, me_loc_date),
                  "thang_truoc": _count_last_month(filter_lot_batches, me_loc_date)},
        "me_chiet": {**_batch_counts(pack_lots, ended_attr="approved_at"),
                    "trong_thang": _count_this_month(pack_lots, me_chiet_date),
                    "thang_truoc": _count_last_month(pack_lots, me_chiet_date)},
        "tank_len_men": _batch_tank_len_men_counts(db),
    }


# Nhãn hiển thị + thuộc tính chứa mã người-đọc-được cho từng loại phạm vi (scope_type) mà
# Deviation/QualityResult dùng — mirror app.js::holdScopeLabel (VIEWS.quality Hold/Release)
# để "Lô/Phạm vi" trên Dashboard hiện đúng mã thay vì UUID scope_id thô.
_SCOPE_MODELS = {"lot": MaterialLot, "batch": BatchExecution, "batch_tank": BatchTank,
                 "batch_filter_lot": BatchFilterLot, "batch_pack_lot": BatchPackLot, "work_order": WorkOrder}
_SCOPE_CODE_ATTR = {"lot": "lot_code", "batch": "batch_code", "batch_tank": "tank_code",
                    "batch_filter_lot": "filter_lot_code", "batch_pack_lot": "pack_lot_code", "work_order": "wo_code"}
# Tên thuộc tính khoá chính của từng model trong _SCOPE_MODELS — dùng để gộp truy vấn theo
# .in_(...) thay vì db.get() riêng từng scope_id (xem qc_attention_alerts()).
_SCOPE_PK_ATTR = {"lot": "lot_id", "batch": "batch_id", "batch_tank": "tank_id",
                  "batch_filter_lot": "filter_lot_id", "batch_pack_lot": "pack_lot_id", "work_order": "wo_id"}
_SCOPE_LABEL_PREFIX = {"lot": "Lô NVL", "batch": "Mẻ SX", "batch_tank": "Tank lên men",
                       "batch_filter_lot": "Lô lọc", "batch_pack_lot": "Lô thành phẩm", "work_order": "WO"}
_SCOPE_ID_ATTR: dict[str, str] = {}


def _scope_code(db: Session, scope_type: str, scope_id: str) -> str | None:
    model = _SCOPE_MODELS.get(scope_type)
    obj = db.get(model, scope_id) if model else None
    return getattr(obj, _SCOPE_CODE_ATTR[scope_type], None) if obj else None


def _scope_label(scope_type: str, scope_code: str | None, scope_id: str) -> str:
    return f"{_SCOPE_LABEL_PREFIX.get(scope_type, scope_type)} {scope_code or scope_id}"


# Dành cho scope_type có "lô cha" (chỉ có nghĩa với scope="lot" hiện tại không cần) — thay cho
# cột "Vật tư"/"SL" trên Dashboard vốn luôn rỗng với các scope_type không phải "lot". Không còn
# scope_type nào cần nhãn lô cha kể từ khi module Nấu-Lọc-Chiết cũ (brew_batch/filter/bottle)
# bị xóa — giữ lại hàm (no-op) làm điểm mở rộng nếu sau này cần cho scope_type mới.
def _parent_label(db: Session, scope_type: str, obj) -> str | None:
    return None


def qc_attention_alerts(db: Session) -> dict:
    """Cảnh báo QC cho Dashboard: gộp lô đang giữ (MaterialLot.status=on_hold) và mọi scope
    đang có deviation MỞ (state != closed) thành 1 danh sách duy nhất — 1 lô vừa hold vừa có
    deviation mở chỉ xuất hiện 1 dòng (key theo scope_type:scope_id), kèm số chỉ tiêu QC đang
    FAIL (giá trị mới nhất/chỉ tiêu, dùng chung logic với _assert_releasable) để biết mức độ
    nghiêm trọng. Không còn gộp CAPA/hiệu chuẩn — 2 loại đó đã có trang riêng (QC Lab, Bảo
    trì/Kiểm định), không thuộc phạm vi "chất lượng lô hàng đang xử lý"."""
    mat_by_id = {m.material_id: m for m in db.execute(select(Material)).scalars().all()}
    items: dict[str, dict] = {}

    hold_lots = db.execute(select(MaterialLot).where(
        MaterialLot.status == LotStatus.ON_HOLD.value, MaterialLot.quantity > 0)).scalars().all()
    for l in hold_lots:
        key = f"lot:{l.lot_id}"
        items[key] = {"scope_type": "lot", "scope_id": l.lot_id, "lot_code": l.lot_code,
                      "scope_code": l.lot_code, "scope_label": _scope_label("lot", l.lot_code, l.lot_id),
                      "material_code": mat_by_id[l.material_id].code if l.material_id in mat_by_id else None,
                      "material_name": mat_by_id[l.material_id].name if l.material_id in mat_by_id else None,
                      "quantity": l.quantity, "uom": l.uom, "parent_label": None, "reasons": ["on_hold"],
                      "deviation_count": 0, "opened_at": None}

    # Mẻ/lô công đoạn bị hold trực tiếp qua quality_status (services/quality.py::
    # set_hold/_cascade_hold_siblings) — không có deviation mở kèm theo thì trước đây KHÔNG bao
    # giờ lộ ra ở đây (chỉ suy luận "on_hold" gián tiếp qua deviation trùng scope), khiến
    # Dashboard "Hold/Release" bỏ sót các hold loại này dù Lịch sử Hold/Release đã ghi nhận
    # đúng. _SCOPE_ID_ATTR hiện rỗng (module Nấu-Lọc-Chiết cũ — scope duy nhất từng cần vòng
    # lặp này — đã bị xóa) nên vòng lặp dưới đây không còn chạy; giữ lại làm điểm mở rộng nếu
    # sau này pipeline "Mẻ sản xuất" cần liệt kê hold trực tiếp tương tự.
    for scope_type, attr in _SCOPE_ID_ATTR.items():
        model = _SCOPE_MODELS[scope_type]
        rows = db.execute(select(model).where(
            model.quality_status == QualityStatus.ON_HOLD.value)).scalars().all()
        for obj in rows:
            scope_id = getattr(obj, attr)
            key = f"{scope_type}:{scope_id}"
            if key not in items:
                code = _scope_code(db, scope_type, scope_id)
                items[key] = {"scope_type": scope_type, "scope_id": scope_id, "lot_code": None,
                              "scope_code": code, "scope_label": _scope_label(scope_type, code, scope_id),
                              "material_code": None, "quantity": None, "uom": None,
                              "parent_label": _parent_label(db, scope_type, obj),
                              "reasons": [], "deviation_count": 0, "opened_at": None}
            if "on_hold" not in items[key]["reasons"]:
                items[key]["reasons"].append("on_hold")

    open_devs = db.execute(select(Deviation).where(
        Deviation.state != DeviationState.CLOSED.value)).scalars().all()
    dev_counts: dict[str, int] = {}
    dev_earliest: dict[str, object] = {}
    for d in open_devs:
        key = f"{d.scope_type}:{d.scope_id}"
        dev_counts[key] = dev_counts.get(key, 0) + 1
        if key not in dev_earliest or d.opened_at < dev_earliest[key]:
            dev_earliest[key] = d.opened_at
        if key not in items:
            lot = db.get(MaterialLot, d.scope_id) if d.scope_type == "lot" else None
            model = _SCOPE_MODELS.get(d.scope_type)
            obj = lot or (db.get(model, d.scope_id) if model else None)
            code = lot.lot_code if lot else _scope_code(db, d.scope_type, d.scope_id)
            items[key] = {"scope_type": d.scope_type, "scope_id": d.scope_id,
                          "lot_code": lot.lot_code if lot else None,
                          "scope_code": code, "scope_label": _scope_label(d.scope_type, code, d.scope_id),
                          "material_code": (mat_by_id[lot.material_id].code
                                           if lot and lot.material_id in mat_by_id else None),
                          "material_name": (mat_by_id[lot.material_id].name
                                           if lot and lot.material_id in mat_by_id else None),
                          "quantity": lot.quantity if lot else None, "uom": lot.uom if lot else None,
                          "parent_label": _parent_label(db, d.scope_type, obj) if obj and d.scope_type != "lot" else None,
                          "reasons": [], "deviation_count": 0, "opened_at": None}
        items[key]["reasons"].append("deviation")
        items[key]["deviation_count"] = dev_counts[key]
        items[key]["opened_at"] = dev_earliest[key]

    # Bản ghi đã được duyệt/hoàn thành dù còn chỉ tiêu FAIL — từ 2026-08-01 duyệt NVL không còn
    # bị chặn bởi FAIL (xem quality.py::_assert_releasable), và pipeline "Mẻ sản xuất" (mẻ nấu/
    # tank lên men/lô lọc/lô thành phẩm/WO nước nấu) không dùng luồng deviation cho FAIL thông
    # thường — 2 khối trên (on_hold/deviation) vì vậy bỏ sót các bản ghi này dù vẫn còn chỉ tiêu
    # FAIL cần chú ý. TRƯỚC ĐÂY chỉ quét scope_type="lot" (lô NVL) — bỏ sót HOÀN TOÀN mọi FAIL ở
    # pipeline "Mẻ sản xuất" (2026-10-16, người dùng báo "có rất nhiều chỉ tiêu đang fail" nhưng
    # Dashboard hiện trống trơn — tra thực tế: 84 kết quả FAIL, 66 ở Lô lọc + 18 ở Lô thành phẩm,
    # 0 ở Lô NVL, nên nhánh cũ không bắt được cái nào). Giờ quét ĐỦ mọi scope_type đã biết
    # (_SCOPE_MODELS) có kết quả QC — material_code/quantity/uom chỉ có ý nghĩa với "lot", scope
    # khác để trống (mirror khối deviation ở trên).
    #
    # Gộp TRƯỚC 1 lần, TOÀN BỘ QualityResult (không lọc theo scope_type) để tự dựng
    # latest_by_scope = {(scope_type, scope_id): {parameter: QualityResult mới nhất}} — dùng
    # CHUNG cho cả vòng phát hiện FAIL dưới đây LẪN vòng tính fail_param_count/fail_params cuối
    # hàm, thay vì gọi quality_svc.latest_results_by_param() (1 SELECT riêng/scope) HAI LẦN cho
    # MỖI scope_id trong TOÀN BỘ lịch sử — sự cố thực tế 2026-11-02: Dashboard cực kỳ chậm, N+1
    # y hệt lỗi đã sửa ở reports.py::material_norm(). Xem quality.py::latest_results_by_param_bulk().
    latest_by_scope = quality_svc.latest_results_by_param_bulk(db)

    for scope_type, model in _SCOPE_MODELS.items():
        scope_ids = [sid for (st, sid) in latest_by_scope if st == scope_type]
        if not scope_ids:
            continue
        # "batch_tank" ghép chuỗi "{tank_id}__len_men_chinh/phu" làm scope_id (1 tank có 2 stage
        # chỉ tiêu riêng, xem qc_catalog.py::batch_tank_scope_id) — không phải khóa chính thật
        # của BatchTank, phải tách lấy đúng tank_id trước khi tra (mirror routers/brewing.py:40).
        real_id_of = {sid: (sid.split("__")[0] if scope_type == "batch_tank" else sid) for sid in scope_ids}
        pk_attr = getattr(model, _SCOPE_PK_ATTR[scope_type])
        # Chia mẻ: scope_ids là MỌI scope từng có kết quả QC, không lọc ngày — riêng scope
        # "batch" đo 02/11/2026 đã 774 và tăng ~390/tháng, sẽ vượt trần 2100 tham số bind của
        # SQL Server khoảng tháng 2/2027. Xem common.py::execute_in_chunks.
        obj_by_real_id = {getattr(o, _SCOPE_PK_ATTR[scope_type]): o for o in execute_in_chunks(
            db, lambda chunk: select(model).where(pk_attr.in_(chunk)),
            set(real_id_of.values()), scalars=True)}
        for scope_id in scope_ids:
            key = f"{scope_type}:{scope_id}"
            if key in items:
                continue
            obj = obj_by_real_id.get(real_id_of[scope_id])
            if not obj:
                continue
            if scope_type == "lot" and obj.quantity <= 0:
                continue
            latest_by_param = latest_by_scope.get((scope_type, scope_id), {})
            if not any(r.status == ResultStatus.FAIL.value for r in latest_by_param.values()):
                continue
            code = getattr(obj, _SCOPE_CODE_ATTR[scope_type], None)
            lot = obj if scope_type == "lot" else None
            items[key] = {"scope_type": scope_type, "scope_id": scope_id, "lot_code": lot.lot_code if lot else None,
                          "scope_code": code, "scope_label": _scope_label(scope_type, code, scope_id),
                          "material_code": mat_by_id[lot.material_id].code if lot and lot.material_id in mat_by_id else None,
                          "material_name": mat_by_id[lot.material_id].name if lot and lot.material_id in mat_by_id else None,
                          "quantity": lot.quantity if lot else None, "uom": lot.uom if lot else None,
                          "parent_label": _parent_label(db, scope_type, obj) if scope_type != "lot" else None,
                          "reasons": ["qc_fail"], "deviation_count": 0, "opened_at": None}

    param_name_by_code = {p.code: p.name for p in db.execute(select(QCParameter)).scalars().all()}
    for key, item in items.items():
        scope_type, scope_id = key.split(":", 1)
        latest_by_param = latest_by_scope.get((scope_type, scope_id), {})
        fail_results = [r for r in latest_by_param.values() if r.status == ResultStatus.FAIL.value]
        item["fail_param_count"] = len(fail_results)
        # Tên chỉ tiêu đang fail (không chỉ đếm số lượng) — để Dashboard hiện ngay "Độ đục,
        # Plato" thay vì phải bấm vào mới biết cụ thể chỉ tiêu nào đang fail.
        item["fail_params"] = [param_name_by_code.get(r.parameter, r.parameter) for r in fail_results]

    out = sorted(items.values(), key=lambda i: (i["opened_at"] is None, i["opened_at"]))
    return {"items": out, "total": len(out)}


def _batch_filter_lot_yield_items(db: Session, date_from, date_to, low_l: float, high_l: float) -> list[dict]:
    """Mirror filter_yield_report.filter_line_yield_report (module Nấu-Lọc-Chiết cũ, theo
    FilterOrderTank) nhưng cho pipeline "Mẻ sản xuất" mới — BatchFilterLotBatch (1 mẻ lọc/lần
    chạy máy) tự là đơn vị atomic trong PHẠM VI 1 lô lọc (không bị tách ghi nhận qua nhiều
    FilterRecord như module cũ). NHƯNG 1 mẻ nấu lớn có thể phải lọc qua NHIỀU lô lọc/tank khác
    nhau mới hết (mỗi lô lọc tự gõ trùng "Mẻ lọc số" — batch_seq_no — để đánh dấu cùng 1 mẻ) —
    "V lọc" thật của mẻ đó là TỔNG của mọi lô lọc cùng batch_seq_no, CỘNG DỒN bất kể khác lô
    lọc/lệnh lọc/tank nguồn (yêu cầu người dùng 2026-09-30, ví dụ thực tế: mẻ 42 tách ra 4 lô lọc
    T11.1378/T12.1376/T1.1375/T2.1374, tổng thật = 113.200 lít chứ không phải 4 dòng riêng lẻ
    20.900/32.500/20.000/39.800). batch_seq_no rỗng (không gõ) không nhóm được với gì -> giữ
    riêng theo từng batch_link_id như cũ.

    Vì 1 nhóm có thể có phần tử kết thúc ở NHIỀU thời điểm khác nhau, lọc theo kỳ [date_from,
    date_to) dựa trên `ended_at` CUỐI CÙNG của nhóm (mẻ chỉ tính "xong" khi phần cuối cùng xong)
    — nên phải nạp TOÀN BỘ batch đã kết thúc (không lọc theo kỳ ngay từ đầu) để không bỏ sót
    phần tử cùng nhóm kết thúc trước `date_from`.

    "Mẻ cuối" (is_final_batch, mẻ vét) chỉ loại nhóm khỏi phân loại khi MỌI phần tử trong nhóm
    đều là mẻ vét — nếu nhóm có ít nhất 1 phần KHÔNG vét, tổng cả nhóm là sản lượng thật của cả
    mẻ (không còn là "vét" nữa) nên vẫn phân loại bình thường theo tổng."""
    all_batches = db.execute(
        select(BatchFilterLotBatch).where(BatchFilterLotBatch.ended_at.is_not(None))
    ).scalars().all()
    batch_ids = [b.batch_link_id for b in all_batches]
    # batch_ids/filter_lot_ids TÍCH LŨY THEO THỜI GIAN (mọi mẻ lọc đã kết thúc, cố ý KHÔNG lọc
    # ngày — xem docstring) — chia mẻ tránh vỡ trần 2100 tham số bind của SQL Server khi phình to
    # (mirror common.py::execute_in_chunks, xem memory item 18/DEPLOY-CONTRACT §2(H)).
    draws = execute_in_chunks(db, lambda chunk: select(BatchFilterLotBatchDraw).where(
        BatchFilterLotBatchDraw.batch_link_id.in_(chunk)), batch_ids, scalars=True)
    draw_hl_by_batch: dict[str, float] = {}
    for d in draws:
        draw_hl_by_batch[d.batch_link_id] = draw_hl_by_batch.get(d.batch_link_id, 0.0) + (d.dich_nha_hl or 0.0)
    filter_lot_ids = {b.filter_lot_id for b in all_batches}
    filter_lots_by_id = {fl.filter_lot_id: fl for fl in execute_in_chunks(
        db, lambda chunk: select(BatchFilterLot).where(BatchFilterLot.filter_lot_id.in_(chunk)),
        filter_lot_ids, scalars=True)}
    from ..models.master import BeerType
    beer_type_ids = {fl.beer_type_id for fl in filter_lots_by_id.values() if fl.beer_type_id}
    beer_types_by_id = {bt.beer_type_id: bt for bt in db.execute(
        select(BeerType).where(BeerType.beer_type_id.in_(beer_type_ids))).scalars().all()} if beer_type_ids else {}

    groups: dict[tuple, list[BatchFilterLotBatch]] = {}
    for b in all_batches:
        key = ("seq", b.batch_seq_no) if b.batch_seq_no else ("solo", b.batch_link_id)
        groups.setdefault(key, []).append(b)

    items = []
    for members in groups.values():
        last_ended = max(m.ended_at for m in members)
        if not (date_from <= last_ended < date_to):
            continue
        # "Ngày bắt đầu" của cả nhóm (mốc SỚM NHẤT) — dùng để tính "Tổng thời gian lọc"/"TB lọc/
        # giờ" ở filter_production_report (yêu cầu người dùng 2026-10-21). started_at optional
        # (field mới từ migration d2e4f6a8b1c3, dữ liệu cũ có thể chưa có) — bỏ qua phần tử thiếu,
        # None nếu KHÔNG phần tử nào trong nhóm có started_at.
        started_candidates = [m.started_at for m in members if m.started_at]
        first_started = min(started_candidates) if started_candidates else None
        v_dich_l = sum(draw_hl_by_batch.get(m.batch_link_id, 0.0) for m in members) * 100
        v_daw_l = sum((m.nuoc_bai_khi_hl or 0.0) for m in members) * 100
        v_l = v_dich_l + v_daw_l
        # "Mẻ cuối" (mẻ vét) của cả NHÓM: CHỈ CẦN 1 lô lọc/mẻ con trong nhóm được đánh dấu là đủ
        # (OR, không phải AND như trước) — yêu cầu người dùng 2026-10-02: "nếu 1 trong các lô lọc
        # của mẻ lọc đó có tích mẻ cuối, thì cả mẻ lọc đó được coi là mẻ cuối". Phân loại
        # Thấp/Bình thường/Cao giờ LUÔN tính theo ngưỡng thật (không còn "cuoi" đè lên, loại khỏi
        # so sánh như trước) — mẻ cuối hay không vẫn so với ngưỡng bình thường để tô màu đỏ/xanh
        # trên "BC hệ lọc" (yêu cầu người dùng: "so sánh với cài đặt này, nếu ở mức thấp thì sẽ
        # màu đỏ, ở mức cao thì sẽ màu xanh, còn nếu mức bình thường thì màu bình thường"). Dashboard
        # "Sản lượng lọc thấp" (low_yield_filter_alerts) tự loại riêng is_final=True khỏi cảnh báo
        # (mẻ vét thấp là chuyện bình thường, không phải cảnh báo hiệu suất).
        is_final = any(m.is_final_batch for m in members)
        cls = classify_yield_l(v_l, low_l, high_l)
        lot_codes = sorted({filter_lots_by_id[m.filter_lot_id].filter_lot_code
                            for m in members if filter_lots_by_id.get(m.filter_lot_id)})
        fl0 = next((filter_lots_by_id.get(m.filter_lot_id) for m in members
                   if filter_lots_by_id.get(m.filter_lot_id)), None)
        bt0 = beer_types_by_id.get(fl0.beer_type_id) if fl0 and fl0.beer_type_id else None
        items.append({
            "batch_link_id": members[0].batch_link_id if len(members) == 1 else None,
            "batch_link_ids": [m.batch_link_id for m in members],
            "batch_seq_no": members[0].batch_seq_no,
            "filter_lot_id": fl0.filter_lot_id if fl0 else None,
            "filter_lot_code": ", ".join(lot_codes) if lot_codes else None,
            "lot_count": len(members),
            "beer_type": bt0.name if bt0 else None,
            "started_at": first_started.isoformat() if first_started else None,
            "ended_at": last_ended.isoformat() if last_ended else None,
            "v_dich_l": round(v_dich_l, 1), "v_daw_l": round(v_daw_l, 1),
            "v_l": round(v_l, 1), "classification": cls, "classification_label": _YIELD_LABEL[cls],
            "is_final": is_final,
        })
    return items


def filter_production_report(db: Session, days: int = 3650, date_from_str: str = None,
                              date_to_str: str = None) -> list[dict]:
    """Báo cáo hệ lọc (tab Báo cáo) — mỗi dòng = 1 MẺ LỌC, nhóm theo `batch_seq_no` qua NHIỀU lô
    lọc nếu có (reuse _batch_filter_lot_yield_items — yêu cầu người dùng 2026-10-01: "Tính theo
    mẻ lọc, ví dụ mẻ lọc 1 xuất hiện tại 2-3-4 lô lọc thì phải cộng dồn vào"). Mỗi dòng kèm:
    - `is_blend`: suy từ SỐ TANK LÊN MEN NGUỒN phân biệt của cả nhóm (> 1 = phối) — KHÔNG dùng
      BatchFilterOrder.blend_mode vì 1 mẻ lọc có thể gộp nhiều lô lọc thuộc nhiều lệnh lọc khác
      nhau, blend_mode của 1 lệnh đơn lẻ không còn đại diện đúng cho cả nhóm.
    - `is_final`: true khi ÍT NHẤT 1 lô lọc/mẻ con trong nhóm là "mẻ cuối" (mẻ vét,
      `BatchFilterLotBatch.is_final_batch`) — OR, không phải AND (yêu cầu người dùng 2026-10-02:
      "nếu 1 trong các lô lọc của mẻ lọc đó có tích mẻ cuối, thì cả mẻ lọc đó được coi là mẻ
      cuối").
    - `classification`/`classification_label`: Thấp/Bình thường/Cao theo ngưỡng thật
      (OpsSetting.filter_line_yield_low_l/high_l) — LUÔN tính, kể cả khi `is_final` (vẫn dùng để
      lọc theo dropdown "Sản lượng"). Riêng việc TÔ MÀU đỏ/xanh cột "Sản lượng lọc" ở frontend/
      xuất Excel thì BỎ QUA dòng `is_final` (đổi lại quyết định 2026-10-02, theo yêu cầu người
      dùng 2026-10-07: "mẻ cuối thì không tính vào hiệu suất, không cần bôi đỏ" — mẻ vét sản
      lượng thấp là chuyện bình thường, không phải cảnh báo hiệu suất, mirror đúng cách
      `low_yield_filter_alerts` đã loại trừ is_final từ trước).
    - `tanks`: tank lên men nguồn, mỗi tank kèm `tank_id`/`tank_lm`/`product_name` (Dịch bia CỦA
      RIÊNG tank đó, VD "B25" + "Sapphire 14oP") — frontend ghép thành nhãn "B25 — Sapphire 14oP"
      và dùng `tank_id` để bấm "truy ngược" xem lại chỉ tiêu CT chính/phụ (chỉ tiêu chất lượng
      TRƯỚC LỌC). Không còn cột "Dịch bia" riêng cho cả nhóm — gắn thẳng vào từng tank (yêu cầu
      người dùng 2026-10-02: "bỏ cột dịch bia, tại cột tank lên men, thêm loại dịch bia vào").
    - `bbt_list`: tank thành phẩm (BBT) đích, mỗi tank kèm `to_bbt`/`beer_type_name` (Loại bia CỦA
      RIÊNG lô lọc đổ vào tank đó) + `filter_lot_id` — frontend ghép thành nhãn "T01 — Sapphire"
      và dùng `filter_lot_id` để bấm xem "Chỉ tiêu Lọc" của lô lọc đó ngay tại báo cáo (yêu cầu
      người dùng 2026-10-02: "Tank thành phẩm cũng tương tự ... bổ sung thêm chỉ tiêu tank thành
      phẩm xem luôn ở màn hình này khi bấm vào").
    - `ended_at`: "Ngày lọc" = mốc kết thúc CUỐI CÙNG của cả nhóm (mirror hàm nguồn).
    - `v_l`: sản lượng lọc (lít), cộng dồn cả nhóm.
    - `beer_type_name`: gộp ĐỦ Loại bia đã gán thẳng trên TỪNG BatchFilterLot của cả nhóm (không
      chỉ 1 lô đại diện) — nếu KHÔNG lô nào trong nhóm có beer_type_id (dữ liệu cũ/thiếu) thì SUY
      từ Product.beer_type_id của tank nguồn thay vì bỏ trống (yêu cầu người dùng 2026-10-01:
      "chưa thấy dịch bia nào").
    Chỉ gồm mẻ lọc ĐÃ KẾT THÚC (mirror _batch_filter_lot_yield_items — "ngày lọc" vô nghĩa với mẻ
    chưa xong). Mặc định `days` tính SERVER-SIDE từ utcnow() (mirror material_norm?days=N) —
    TRÁNH NHẬN datetime thô từ client vì _batch_filter_lot_yield_items so sánh NGAY TRONG PYTHON
    (không phải tầng SQL), 1 datetime thiếu tzinfo (naive) sẽ vỡ TypeError khi so với `ended_at`
    tz-aware đọc từ CSDL (2026-10-01, audit báo cáo "Hệ lọc"). Khi người dùng chọn "Từ ngày - Đến
    ngày" tường minh (date_from_str/date_to_str, dạng "yyyy-mm-dd", HIỂU LÀ ngày giờ VN), quy đổi
    qua `_vn_day_start_utc` (tz-aware) trước khi dùng — tránh đúng lỗi cũ chứ không bỏ hẳn tính
    năng chọn khoảng ngày (yêu cầu người dùng 2026-10-21: "thêm 1 giá trị chọn từ ngày đến
    ngày"). `date_to_str` lấy TRỌN ngày đó (mốc loại trừ = đầu ngày VN kế tiếp).
    Prefetch hàng loạt theo ID, không query trong vòng lặp."""
    from . import ops_setting as ops_setting_svc
    settings = ops_setting_svc.get_settings(db)
    if date_from_str and date_to_str:
        date_from = _vn_day_start_utc(date.fromisoformat(date_from_str))
        date_to = _vn_day_start_utc(date.fromisoformat(date_to_str) + timedelta(days=1))
    else:
        date_to = utcnow()
        date_from = date_to - timedelta(days=days)
    base_items = _batch_filter_lot_yield_items(
        db, date_from, date_to, settings.filter_line_yield_low_l, settings.filter_line_yield_high_l)
    if not base_items:
        return []
    all_batch_ids = {bid for it in base_items for bid in it["batch_link_ids"]}
    # Rà soát 2026-12, lỗi #14 "ultrareview" (CEO đọc được): `days` mặc định 3650 (10 năm) nên
    # các tập ID dưới đây (mẻ lọc/lô lọc/tank/sản phẩm/loại bia) tích luỹ TOÀN BỘ lịch sử, không
    # giới hạn như các hàm khác cùng file — phải bọc execute_in_chunks (mirror warehouse.py) để
    # tránh vỡ giới hạn 2.100 tham số bind/câu lệnh của SQL Server khi dữ liệu đã tích đủ lớn.
    batches_by_id = {b.batch_link_id: b for b in execute_in_chunks(db, lambda chunk: select(
        BatchFilterLotBatch).where(BatchFilterLotBatch.batch_link_id.in_(chunk)),
        all_batch_ids, scalars=True)}
    filter_lot_ids = {b.filter_lot_id for b in batches_by_id.values()}
    filter_lots_by_id = {fl.filter_lot_id: fl for fl in execute_in_chunks(db, lambda chunk: select(
        BatchFilterLot).where(BatchFilterLot.filter_lot_id.in_(chunk)),
        filter_lot_ids, scalars=True)}
    sources = execute_in_chunks(db, lambda chunk: select(BatchFilterLotSource).where(
        BatchFilterLotSource.filter_lot_id.in_(chunk)), filter_lot_ids, scalars=True)
    sources_by_lot: dict[str, list] = {}
    for s in sources:
        sources_by_lot.setdefault(s.filter_lot_id, []).append(s)
    tank_ids = {s.source_tank_id for s in sources if s.source_type == "tank" and s.source_tank_id}
    tanks_by_id = {t.tank_id: t for t in execute_in_chunks(db, lambda chunk: select(
        BatchTank).where(BatchTank.tank_id.in_(chunk)), tank_ids, scalars=True)} if tank_ids else {}
    # Dịch bia (Product) của tank nguồn — cũng dùng làm DỰ PHÒNG suy ra "Loại bia" khi bản thân
    # BatchFilterLot chưa gán beer_type_id (dữ liệu cũ/thiếu sót) — yêu cầu người dùng 2026-10-01:
    # "chưa thấy dịch bia nào".
    product_ids = {t.product_id for t in tanks_by_id.values() if t.product_id}
    products_by_id = {p.product_id: p for p in execute_in_chunks(db, lambda chunk: select(
        Product).where(Product.product_id.in_(chunk)), product_ids, scalars=True)} if product_ids else {}
    fallback_beer_type_ids = {p.beer_type_id for p in products_by_id.values() if p.beer_type_id}
    # explicit_beer_type_ids: beer_type_id gán THẲNG trên TỪNG BatchFilterLot của cả nhóm (không
    # chỉ 1 lô đại diện như `it["beer_type"]` của _batch_filter_lot_yield_items) — cần để hiện
    # ĐỦ khi 1 mẻ lọc Phối gộp nhiều lô lọc có Loại bia khác nhau (xem giải thích ở dưới).
    explicit_beer_type_ids = {fl.beer_type_id for fl in filter_lots_by_id.values() if fl.beer_type_id}
    beer_type_ids = fallback_beer_type_ids | explicit_beer_type_ids
    beer_types_by_id = {bt.beer_type_id: bt for bt in execute_in_chunks(db, lambda chunk: select(
        BeerType).where(BeerType.beer_type_id.in_(chunk)), beer_type_ids, scalars=True)} if beer_type_ids else {}

    rows = []
    for it in base_items:
        member_lot_ids = {batches_by_id[bid].filter_lot_id for bid in it["batch_link_ids"] if bid in batches_by_id}
        # tanks_in_group: tank nguồn (Lên men) kèm ĐÚNG Dịch bia của riêng tank đó — gắn thẳng
        # vào nhãn (VD "B25 — Sapphire 14oP") thay vì tách riêng 1 cột "Dịch bia" chung cho cả
        # nhóm (yêu cầu người dùng 2026-10-02: "bỏ cột dịch bia, ... thêm loại dịch bia vào" cột
        # Tank lên men). bbt_by_code: tank thành phẩm kèm ĐÚNG Loại bia của riêng lô lọc đổ vào
        # tank đó (không phải Loại bia gộp cả nhóm) + filter_lot_id để bấm xem "Chỉ tiêu Lọc"
        # ngay tại đây (yêu cầu: "Tank thành phẩm cũng tương tự ... bổ sung thêm chỉ tiêu tank
        # thành phẩm xem luôn ở màn hình này khi bấm vào").
        tanks_in_group: dict[str, dict] = {}
        bbt_by_code: dict[str, dict] = {}
        explicit_beer_type_names = set()
        fallback_beer_type_names = set()
        for lot_id in member_lot_ids:
            fl = filter_lots_by_id.get(lot_id)
            fl_explicit = set()
            if fl and fl.beer_type_id:
                bt = beer_types_by_id.get(fl.beer_type_id)
                if bt:
                    fl_explicit.add(bt.name)
                    explicit_beer_type_names.add(bt.name)
            fl_fallback = set()
            for s in sources_by_lot.get(lot_id, []):
                if s.source_type == "tank":
                    t = tanks_by_id.get(s.source_tank_id)
                    if t:
                        product = products_by_id.get(t.product_id)
                        tanks_in_group[t.tank_id] = {"tank_lm": t.tank_lm or t.tank_code,
                                                     "product_name": product.name if product else None}
                        if product and product.beer_type_id:
                            bt = beer_types_by_id.get(product.beer_type_id)
                            if bt:
                                fl_fallback.add(bt.name)
                                fallback_beer_type_names.add(bt.name)
            if fl and fl.to_bbt and fl.to_bbt not in bbt_by_code:
                fl_beer_type_name = ", ".join(sorted(fl_explicit)) or ", ".join(sorted(fl_fallback)) or None
                bbt_by_code[fl.to_bbt] = {"to_bbt": fl.to_bbt, "beer_type_name": fl_beer_type_name,
                                          "filter_lot_id": fl.filter_lot_id}
        # Mẻ lọc Phối có thể gộp nhiều lô lọc gán Loại bia KHÁC nhau (VD lọc chung Sapphire +
        # Legend) — trước đây chỉ lấy `it["beer_type"]` của 1 lô ĐẠI DIỆN (fl0 — xem
        # _batch_filter_lot_yield_items), bỏ sót Loại bia của các lô còn lại trong nhóm (yêu cầu
        # người dùng 2026-10-01: "nếu phối thì hiện ra cả 2 loại dịch"). Giờ gộp ĐỦ mọi Loại bia
        # đã gán thẳng trên TỪNG lô của cả nhóm; chỉ dùng tới fallback (suy từ Product của tank
        # nguồn) khi KHÔNG lô nào trong nhóm có beer_type_id.
        beer_type_name = ", ".join(sorted(explicit_beer_type_names)) or ", ".join(sorted(fallback_beer_type_names)) or None
        # Tổng thời gian lọc (giờ)/TB lọc mỗi giờ — cần CẢ started_at lẫn ended_at; None nếu
        # thiếu started_at (dữ liệu cũ, xem _batch_filter_lot_yield_items) hoặc 2 mốc trùng/lệch
        # (duration <= 0, dữ liệu nhập tay sai thứ tự) để tránh chia 0/âm (yêu cầu người dùng
        # 2026-10-21: "cột tổng thời gian lọc, trung bình mỗi giờ lọc được").
        duration_hours = None
        if it["started_at"] and it["ended_at"]:
            delta_h = (datetime.fromisoformat(it["ended_at"]) - datetime.fromisoformat(it["started_at"])).total_seconds() / 3600
            if delta_h > 0:
                duration_hours = round(delta_h, 2)
        avg_l_per_hour = round(it["v_l"] / duration_hours, 1) if duration_hours else None
        # % Hiệu suất = sản lượng thật / sản lượng CHUẨN 100% (1 giá trị chung cho mọi mẻ lọc,
        # OpsSetting.filter_batch_target_l — yêu cầu người dùng 2026-10-21, ví dụ: khai 200.000
        # lít, lọc được 100.000 lít -> 50%).
        efficiency_pct = (round(it["v_l"] / settings.filter_batch_target_l * 100, 1)
                         if settings.filter_batch_target_l > 0 else None)
        rows.append({
            "batch_seq_no": it["batch_seq_no"], "lot_count": it["lot_count"],
            "filter_lot_code": it["filter_lot_code"], "filter_lot_id": it["filter_lot_id"],
            "started_at": it["started_at"], "ended_at": it["ended_at"], "v_l": it["v_l"],
            "duration_hours": duration_hours, "avg_l_per_hour": avg_l_per_hour,
            "efficiency_pct": efficiency_pct,
            "beer_type_name": beer_type_name,
            "is_blend": len(tanks_in_group) > 1,
            "is_final": it["is_final"],
            "classification": it["classification"], "classification_label": it["classification_label"],
            "tanks": [{"tank_id": tid, "tank_lm": v["tank_lm"], "product_name": v["product_name"]}
                     for tid, v in sorted(tanks_in_group.items(), key=lambda x: x[1]["tank_lm"] or "")],
            "bbt_list": [bbt_by_code[code] for code in sorted(bbt_by_code)],
        })
    rows.sort(key=lambda r: r["ended_at"] or "", reverse=True)
    return rows


def filter_line_utilization_report(db: Session, year: int = None, month: int = None,
                                   date_from_str: str = None, date_to_str: str = None) -> dict:
    """Báo cáo "Hiệu suất hệ lọc theo tháng" (tab Báo cáo › Hệ lọc) — % thời gian hệ lọc CHẠY so
    với thời gian không chạy trong 1 kỳ, kèm tổng sản lượng dịch lọc (lít) — yêu cầu người dùng
    2026-11-11: "Tạo cho tôi 1 báo cáo ở modul hệ lọc như tính ở trên, có thời gian không lọc và
    thời gian lọc, %, số giờ, số lít dịch/tháng, cho chọn theo tháng" (mirror đúng cách tính tay
    đã làm thủ công qua filter-production trước đó trong hội thoại: tổng `duration_hours` cộng
    dồn mọi mẻ lọc / tổng giờ lịch của kỳ). Bổ sung 2026-11-11 (sau khi dùng thử): "thêm cho tôi
    chức năng chọn từ ngày đến ngày, cho biết thời gian bắt đầu gần nhất của ngày đó, và kết thúc
    của mẻ cuối cùng" — 2 kỳ, chọn 1 trong 2 (year+month HOẶC date_from_str+date_to_str, mirror
    filter_production_report nhận days/date_from_str/date_to_str): "month" theo lịch (năm+tháng),
    "range" theo khoảng ngày tường minh (quy đổi qua `_vn_day_start_utc`, TRỌN ngày date_to_str —
    mốc loại trừ = đầu ngày VN kế tiếp, mirror filter_production_report). Thiếu cả 2 kỳ -> lỗi
    409 rõ ràng thay vì TypeError khi date(None, None, 1).

    Khung giờ LỊCH dùng để chia % là LŨY KẾ tính đến thời điểm hiện tại nếu kỳ đang chạy dở (đảo
    lại quyết định cũ 2026-11-11 ở trên — người dùng phản hồi 2026-11-15: "% ở biểu đồ là lũy kế
    chứ không phải 1 tháng", xem ví dụ thực tế: chọn tháng 11 khi mới ngày 15 mà vẫn chia cho
    "30 ngày x 24h" làm % trông thấp giả tạo vì tính cả phần ngày CHƯA TỚI của tháng — không phải
    "máy đang rảnh"). `window_end` (mốc loại trừ TRỌN kỳ) bị CLAMP lại = min(window_end, hiện tại)
    khi mốc đó rơi vào tương lai — áp dụng CHUNG cho cả 2 kiểu kỳ (month/range, VD "đến ngày" chọn
    đúng hôm nay cũng bị clamp y hệt, không chỉ riêng "theo tháng"). Kỳ đã kết thúc hẳn (tháng
    trước, hoặc "đến ngày" là ngày quá khứ) không bị ảnh hưởng gì (window_end vốn đã < hiện tại).
    `days_in_period` theo đó có thể là SỐ THỰC (lũy kế, VD 14.58 ngày) thay vì luôn là số nguyên —
    `in_progress=True` báo cho frontend biết để đổi nhãn hiển thị cho đúng bản chất.

    `running_hours`: TỔNG CỘNG DỒN `duration_hours` (ended_at - started_at) của MỌI mẻ lọc (nhóm
    theo batch_seq_no, mirror _batch_filter_lot_yield_items) có `ended_at` rơi trong kỳ — mẻ
    thiếu started_at (dữ liệu cũ) hoặc duration <= 0 (lệch thứ tự) bị loại khỏi running_hours
    (không tính được) nhưng VẪN cộng vào `total_liters`/`batch_count` (sản lượng/số mẻ vẫn biết,
    chỉ riêng thời lượng không biết) — đếm riêng ở `batches_missing_duration` để biết độ tin cậy
    của % tính được.

    `first_started_at`/`last_ended_at`: mốc SỚM NHẤT (`started_at`) và TRỄ NHẤT (`ended_at`)
    trong TOÀN BỘ mẻ lọc của kỳ — "thời gian bắt đầu gần nhất" và "kết thúc của mẻ cuối cùng" yêu
    cầu người dùng ở trên. None nếu kỳ không có mẻ lọc nào.

    LƯU Ý: nếu nhà máy có NHIỀU lô lọc/tank chạy ĐỒNG THỜI (mẻ lọc tiếp theo bắt đầu trước khi mẻ
    trước kết thúc hẳn — xảy ra thật trong dữ liệu, VD mẻ 108 bắt đầu 07/11 01:45 trong khi mẻ 107
    còn chạy tới 06:15), `running_hours` CỘNG DỒN cả phần chồng lấn đó — `running_pct` vì vậy có
    thể vượt 100% nếu hệ lọc chạy song song nhiều lô cùng lúc một cách đáng kể trong kỳ. Đây là
    tính đúng theo PHƯƠNG PHÁP đã thống nhất với người dùng (tổng giờ chạy / tổng giờ lịch), không
    clamp lại — vượt 100% tự nó là tín hiệu đáng chú ý (nhiều dòng/lô chạy song song)."""
    if date_from_str and date_to_str:
        mode = "range"
        d_from = date.fromisoformat(date_from_str)
        d_to = date.fromisoformat(date_to_str)
        window_start = _vn_day_start_utc(d_from)
        window_end = _vn_day_start_utc(d_to + timedelta(days=1))
    elif year is not None and month is not None:
        mode = "month"
        window_start = _vn_day_start_utc(date(year, month, 1))
        next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        window_end = _vn_day_start_utc(next_month)
    else:
        raise DomainError("Cần chọn Năm + Tháng, hoặc Từ ngày - Đến ngày.")

    now = utcnow()
    # Chi clamp khi "hien tai" thuc su nam TRONG ky (window_start <= now < window_end) -- ky da
    # ket thuc han (now >= window_end, VD thang truoc) hoac con CHUA toi (now < window_start, VD
    # nam tuong lai dung trong test) deu giu nguyen window_end, khong clamp nham thanh so am/0.
    in_progress = window_start <= now < window_end
    effective_end = now if in_progress else window_end
    days_in_period = round((effective_end - window_start).total_seconds() / 86400, 2)
    total_hours = round(days_in_period * 24.0, 1)

    from . import ops_setting as ops_setting_svc
    settings = ops_setting_svc.get_settings(db)
    base_items = _batch_filter_lot_yield_items(
        db, window_start, effective_end, settings.filter_line_yield_low_l, settings.filter_line_yield_high_l)

    running_hours = 0.0
    total_liters = 0.0
    batches_missing_duration = 0
    started_list = []
    ended_list = []
    for it in base_items:
        total_liters += it["v_l"]
        if it["started_at"]:
            started_list.append(it["started_at"])
        if it["ended_at"]:
            ended_list.append(it["ended_at"])
        delta_h = None
        if it["started_at"] and it["ended_at"]:
            delta_h = (datetime.fromisoformat(it["ended_at"]) - datetime.fromisoformat(it["started_at"])).total_seconds() / 3600
        if delta_h and delta_h > 0:
            running_hours += delta_h
        else:
            batches_missing_duration += 1

    running_hours = round(running_hours, 2)
    idle_hours = round(total_hours - running_hours, 2)
    running_pct = round(running_hours / total_hours * 100, 1) if total_hours else None
    idle_pct = round(100 - running_pct, 1) if running_pct is not None else None

    return {
        "mode": mode,
        "year": year if mode == "month" else None, "month": month if mode == "month" else None,
        "date_from": date_from_str if mode == "range" else None,
        "date_to": date_to_str if mode == "range" else None,
        "days_in_period": days_in_period,
        "in_progress": in_progress,
        "as_of": effective_end.isoformat() if in_progress else None,
        "total_hours": total_hours,
        "running_hours": running_hours,
        "idle_hours": idle_hours,
        "running_pct": running_pct,
        "idle_pct": idle_pct,
        "total_liters": round(total_liters, 1),
        "batch_count": len(base_items),
        "batches_missing_duration": batches_missing_duration,
        "first_started_at": min(started_list) if started_list else None,
        "last_ended_at": max(ended_list) if ended_list else None,
    }


def _fmt_vn_dt(iso_str: Optional[str]) -> str:
    """ISO UTC (từ filter_production_report) -> chuỗi hiển thị giờ Việt Nam (UTC+7, cố định —
    không có nhà máy nào ở múi giờ khác) dạng dd/mm/yyyy HH:MM, mirror fmt() ở frontend (vốn tự
    quy đổi theo giờ trình duyệt — ở đây quy đổi tay vì file Excel xuất ra không chạy JS)."""
    if not iso_str:
        return ""
    return (datetime.fromisoformat(iso_str) + VN_OFFSET).strftime("%d/%m/%Y %H:%M")


def export_filter_production_xlsx(db: Session, days: int = 3650, date_from_str: str = None,
                                   date_to_str: str = None) -> bytes:
    """Xuất báo cáo hệ lọc (filter_production_report) ra file .xlsx thật — mirror
    import_mapping.py::export_report (cùng dùng openpyxl, đã là dependency sẵn có, không cần
    thêm thư viện) — yêu cầu người dùng 2026-10-01: "thêm mục xuất ra file excel". Bổ sung
    2026-10-21: cột Ngày bắt đầu/Ngày kết thúc/Tổng thời gian lọc/TB lọc mỗi giờ/% Hiệu suất +
    3 dòng tổng kết TB/Lớn nhất/Nhỏ nhất cuối file (mirror đúng web — xem renderFilterReport)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    import io

    rows = filter_production_report(db, days, date_from_str, date_to_str)
    wb = Workbook()
    ws = wb.active
    ws.title = "Hệ lọc"
    headers = ["Mẻ lọc số", "Lô lọc", "Kiểu", "Mẻ cuối", "Tank lên men", "Tank thành phẩm",
              "Ngày bắt đầu", "Ngày kết thúc", "Tổng thời gian lọc (giờ)", "Sản lượng lọc (lít)",
              "TB lọc/giờ (lít)", "% Hiệu suất", "Loại bia"]
    ws.append(headers)
    # Tô màu cột "Sản lượng lọc" theo đúng phân loại Thấp/Cao (mirror màu đỏ/xanh trên web) — BỎ
    # QUA dòng "Mẻ cuối" (không tô), mẻ vét sản lượng thấp là chuyện bình thường, không phải cảnh
    # báo hiệu suất (đổi lại quyết định 2026-10-02, theo yêu cầu người dùng 2026-10-07).
    fill_by_cls = {"thap": PatternFill("solid", fgColor="FFC7CE"), "cao": PatternFill("solid", fgColor="C6EFCE")}
    v_l_col = headers.index("Sản lượng lọc (lít)") + 1
    # Mỗi tank/BBT kèm thẳng Dịch bia/Loại bia của riêng nó (VD "B25 - Sapphire 14oP") — bỏ cột
    # "Dịch bia" chung cho cả nhóm (yêu cầu người dùng 2026-10-02: "bỏ cột dịch bia ... thêm loại
    # dịch bia vào" cột Tank lên men/Tank thành phẩm).
    tank_label = lambda t: f'{t["tank_lm"]} - {t["product_name"]}' if t["product_name"] else t["tank_lm"]
    bbt_label = lambda b: f'{b["to_bbt"]} - {b["beer_type_name"]}' if b["beer_type_name"] else b["to_bbt"]
    for r in rows:
        ws.append([
            r["batch_seq_no"] or "", r["filter_lot_code"] or "",
            "Phối" if r["is_blend"] else "Không phối",
            "Mẻ cuối" if r["is_final"] else "",
            ", ".join(tank_label(t) for t in r["tanks"] if t["tank_lm"]),
            ", ".join(bbt_label(b) for b in r["bbt_list"]),
            _fmt_vn_dt(r["started_at"]), _fmt_vn_dt(r["ended_at"]),
            r["duration_hours"] if r["duration_hours"] is not None else "",
            r["v_l"],
            r["avg_l_per_hour"] if r["avg_l_per_hour"] is not None else "",
            r["efficiency_pct"] if r["efficiency_pct"] is not None else "",
            r["beer_type_name"] or "",
        ])
        fill = fill_by_cls.get(r["classification"]) if not r["is_final"] else None
        if fill:
            ws.cell(row=ws.max_row, column=v_l_col).fill = fill
    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[chr(64 + col_idx)].width = 18
    # Tổng kết TB/Lớn nhất/Nhỏ nhất của "Sản lượng lọc (lít)" trên TOÀN BỘ các dòng đã xuất — Nhỏ
    # nhất loại trừ "Mẻ cuối" (mẻ vét sản lượng thấp là bình thường, không phản ánh hiệu suất thật
    # — mirror is_final đã loại trừ ở low_yield_filter_alerts/tô màu) — yêu cầu người dùng
    # 2026-10-21: "giá trị trung bình của toàn bộ ngày đó, giá trị lớn nhất, giá trị nhỏ nhất
    # (giá trị nhỏ nhất không tính mẻ nào là mẻ cuối)".
    if rows:
        v_all = [r["v_l"] for r in rows]
        v_for_min = [r["v_l"] for r in rows if not r["is_final"]]
        ws.append([])
        bold = Font(bold=True)
        for label, value in [
            ("TB sản lượng lọc (lít)", round(sum(v_all) / len(v_all), 1)),
            ("Lớn nhất (lít)", max(v_all)),
            ("Nhỏ nhất (lít, không tính Mẻ cuối)", min(v_for_min) if v_for_min else "—"),
        ]:
            ws.append([label])
            ws.cell(row=ws.max_row, column=1).font = bold
            ws.cell(row=ws.max_row, column=v_l_col, value=value).font = bold
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pack_line_gantt_report(db: Session, days: int = 3650, date_from_str: str = None,
                           date_to_str: str = None) -> dict:
    """Báo cáo "Dây chuyền chiết" (tab Báo cáo) — 1 biểu đồ Gantt/timeline cho MỖI dây chuyền
    đóng gói (BatchPackLot.line, free-text khớp ProductionLine.code kind="line"), thể hiện
    khoảng thời gian ĐANG CHIẾT (mỗi thanh = 1 ca ĐÃ xác nhận xong — có đủ cả SL lẫn giờ bắt
    đầu/kết thúc, mirror đúng điều kiện BatchPackLot.ended_at property: "ca thiếu 1 trong 2
    không tính") — khoảng trống giữa các thanh = KHÔNG CHIẾT (yêu cầu người dùng 2026-10-21:
    "căn cứ vào giờ bắt đầu và giờ kết thúc của dây chuyền chiết ... thể hiện khoảng thời gian
    chiết và thời gian không chiết").

    Dùng dữ liệu CA (ca1/2/3_start_at/end_at/qty) thay vì bao trọn pack_date->ended_at của cả
    lô, vì 1 lô chiết có thể trải qua nhiều ca KHÔNG LIÊN TỤC (ca1 xong, dừng, vài giờ/ngày sau
    mới chạy ca2) — dùng bao trọn sẽ tính nhầm khoảng dừng đó thành "đang chiết".

    - `lot_count` ("Số lần chiết"): đếm SỐ LÔ CHIẾT (BatchPackLot) có `line` này trong kỳ — MỖI
      LÔ = 1 LẦN CHIẾT của dây chuyền đó (yêu cầu người dùng: "mỗi lần line đó tính là 1 lô
      chiết của line đó") — đếm theo lô, KHÔNG theo số ca, kể cả lô chưa khai ca nào vẫn tính.
    - `total_duration_hours` ("Tổng thời gian đã chiết"): tổng CỘNG DỒN đúng các khoảng ca đã vẽ
      trên biểu đồ (nhất quán với chính biểu đồ — không tính khoảng dừng giữa các ca).
    - Gồm CẢ dây chuyền đang active mà KHÔNG có lô nào trong kỳ (lot_count=0, segments=[]) để
      thấy ngay dây chuyền nào "trắng" trong kỳ, không chỉ liệt kê dây chuyền có hoạt động.
    Lọc theo kỳ dựa trên `pack_date` (mốc bắt đầu chiết, mirror cách màn "Lô thành phẩm" lọc
    theo năm) — mirror filter_production_report cho cách nhận days/date_from_str/date_to_str
    (custom date range qua `_vn_day_start_utc`, tránh lỗi naive/tz-aware)."""
    if date_from_str and date_to_str:
        date_from = _vn_day_start_utc(date.fromisoformat(date_from_str))
        date_to = _vn_day_start_utc(date.fromisoformat(date_to_str) + timedelta(days=1))
    else:
        date_to = utcnow()
        date_from = date_to - timedelta(days=days)

    lots = db.execute(select(BatchPackLot).where(
        BatchPackLot.pack_date >= date_from, BatchPackLot.pack_date < date_to,
        BatchPackLot.line.is_not(None), BatchPackLot.line != "")).scalars().all()
    lines_catalog = db.execute(select(ProductionLine).where(
        ProductionLine.kind == "line", ProductionLine.active == true())).scalars().all()
    line_names = {l.code: l.name for l in lines_catalog}

    by_line: dict[str, dict] = {}
    for lot in lots:
        entry = by_line.setdefault(lot.line, {"lot_count": 0, "segments": []})
        entry["lot_count"] += 1
        for n in (1, 2, 3):
            qty, start, end = (getattr(lot, f"ca{n}_qty"), getattr(lot, f"ca{n}_start_at"),
                               getattr(lot, f"ca{n}_end_at"))
            if qty is not None and start is not None and end is not None and end > start:
                entry["segments"].append({"start_at": start.isoformat(), "end_at": end.isoformat(),
                                          "pack_lot_code": lot.pack_lot_code, "ca": n, "qty": qty})
    for code in line_names:
        by_line.setdefault(code, {"lot_count": 0, "segments": []})

    all_starts = [s["start_at"] for e in by_line.values() for s in e["segments"]]
    all_ends = [s["end_at"] for e in by_line.values() for s in e["segments"]]
    window_from = min(all_starts) if all_starts else date_from.isoformat()
    window_to = max(all_ends) if all_ends else date_to.isoformat()

    out_lines = []
    for code, entry in sorted(by_line.items()):
        total_seconds = sum(
            (datetime.fromisoformat(s["end_at"]) - datetime.fromisoformat(s["start_at"])).total_seconds()
            for s in entry["segments"])
        out_lines.append({
            "line": code, "line_name": line_names.get(code),
            "lot_count": entry["lot_count"],
            "total_duration_hours": round(total_seconds / 3600, 1),
            "segments": sorted(entry["segments"], key=lambda s: s["start_at"]),
        })
    return {"from": window_from, "to": window_to, "lines": out_lines}


def low_yield_filter_alerts(db: Session, days: int = 5, limit: int = 5) -> dict:
    """Cảnh báo sản lượng lọc thấp cho Dashboard — pipeline "Mẻ sản xuất" mới (yêu cầu người
    dùng 2026-09-02: đổi nguồn từ module Nấu-Lọc-Chiết cũ sang BatchFilterLotBatch, tính toán
    tương tự y hệt cách cũ — xem _batch_filter_lot_yield_items). Trong N ngày gần nhất (mặc
    định 5, tính theo `ended_at` — thời điểm kết thúc mẻ lọc), chỉ giữ classification="thap" VÀ
    is_final=False (mẻ cuối/mẻ vét vốn dĩ thấp — không phải cảnh báo hiệu suất thật, xem
    _batch_filter_lot_yield_items), sắp theo V lọc thấp nhất lên trước (mẻ hụt sản lượng nặng
    nhất đáng chú ý nhất), giới hạn top N dòng — mirror qc_attention_alerts (widget cảnh báo gọn
    trên Dashboard)."""
    from . import ops_setting as ops_setting_svc
    settings = ops_setting_svc.get_settings(db)
    date_to = utcnow()
    date_from = date_to - timedelta(days=days)
    all_items = _batch_filter_lot_yield_items(
        db, date_from, date_to, settings.filter_line_yield_low_l, settings.filter_line_yield_high_l)
    low_items = sorted((it for it in all_items if it["classification"] == "thap" and not it["is_final"]),
                       key=lambda it: it["v_l"])
    return {"items": low_items[:limit], "total": len(low_items),
            "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
            "low_l": settings.filter_line_yield_low_l}


def overdue_action_alerts(db: Session) -> dict:
    """Cảnh báo Deviation/CAPA quá hạn xử lý cho Dashboard: gộp Deviation và CAPA đang mở
    (state != closed) có `due_date` đã qua thành 1 danh sách, sắp theo số ngày quá hạn giảm dần
    (nặng nhất lên đầu) — mirror qc_attention_alerts/low_yield_filter_alerts (widget cảnh báo
    gọn trên Dashboard). Deviation/CAPA chưa đặt due_date hoặc chưa quá hạn không xuất hiện."""
    today = _local_date(utcnow())
    items = []

    devs = db.execute(select(Deviation).where(
        Deviation.due_date.isnot(None), Deviation.state != DeviationState.CLOSED.value
    )).scalars().all()
    for d in devs:
        due = d.due_date.date() if hasattr(d.due_date, "date") else d.due_date
        if due >= today:
            continue
        items.append({
            "kind": "deviation", "code": d.deviation_code, "title": d.reason,
            "severity": d.severity, "state": d.state, "due_date": d.due_date,
            "days_overdue": (today - due).days, "opened_by": d.opened_by,
        })

    capas = db.execute(select(CAPA).where(
        CAPA.due_date.isnot(None), CAPA.state != "closed"
    )).scalars().all()
    for c in capas:
        due = c.due_date.date() if hasattr(c.due_date, "date") else c.due_date
        if due >= today:
            continue
        items.append({
            "kind": "capa", "code": c.capa_code, "title": c.title,
            "severity": c.severity, "state": c.state, "due_date": c.due_date,
            "days_overdue": (today - due).days, "opened_by": c.opened_by,
        })

    items.sort(key=lambda it: it["days_overdue"], reverse=True)
    return {"items": items, "total": len(items)}


def bottled_not_approved_report(db: Session) -> dict:
    """Báo cáo "Đã chiết nhưng chưa duyệt" — pipeline "Mẻ sản xuất" mới (yêu cầu người dùng
    2026-09-02: đổi nguồn từ BottleRecord (module cũ) sang BatchPackLot). BatchPackLot.approved
    giữ ĐÚNG vai trò như BottleRecord.approved (KCS duyệt chỉ tiêu — mirror approve_pack_lot,
    tách biệt với release_pack_lot_to_wms/"Duyệt nhập kho" là bước RIÊNG của Giám đốc SX) —
    không có mốc "ended_at" riêng như BottleRecord nên dùng `created_at` (thời điểm ghi nhận đã
    chiết) làm mốc "đang chờ từ khi nào", trước đây không có báo cáo/bộ lọc riêng cho khoảng
    trống này nên dễ bị bỏ sót, hàng chiết xong nằm chờ vô thời hạn mà không ai để ý."""
    from ..models.master import BeerType
    rows = db.execute(select(BatchPackLot).where(
        BatchPackLot.approved == false()
    ).order_by(BatchPackLot.created_at)).scalars().all()
    products = {p.finished_product_id: p for p in db.execute(select(FinishedProduct)).scalars().all()}
    filter_lot_ids = {p.filter_lot_id for p in rows}
    filter_lots_by_id = {fl.filter_lot_id: fl for fl in db.execute(
        select(BatchFilterLot).where(BatchFilterLot.filter_lot_id.in_(filter_lot_ids))).scalars().all()} if filter_lot_ids else {}
    beer_type_ids = {fl.beer_type_id for fl in filter_lots_by_id.values() if fl.beer_type_id}
    beer_types_by_id = {bt.beer_type_id: bt for bt in db.execute(
        select(BeerType).where(BeerType.beer_type_id.in_(beer_type_ids))).scalars().all()} if beer_type_ids else {}
    now = utcnow()
    items = []
    for p in rows:
        fp = products.get(p.finished_product_id)
        fl = filter_lots_by_id.get(p.filter_lot_id)
        bt = beer_types_by_id.get(fl.beer_type_id) if fl and fl.beer_type_id else None
        items.append({
            "pack_lot_id": p.pack_lot_id, "pack_lot_code": p.pack_lot_code, "beer_type": bt.name if bt else None,
            "finished_product_code": fp.code if fp else None, "finished_product_name": fp.name if fp else None,
            "from_bbt": p.from_bbt, "created_at": p.created_at,
            "hours_waiting": round((now - p.created_at).total_seconds() / 3600, 1),
            "qty": p.qty, "ca1_qty": p.ca1_qty, "ca2_qty": p.ca2_qty, "ca3_qty": p.ca3_qty,
        })
    return {"items": items, "total": len(items)}


_COMPANY_OVERVIEW_NUMERIC_FIELDS = (
    "me_nau_thang_nay", "tank_dang_dung", "tank_tong", "qc_fail_count", "hold_count",
    "deviation_count", "chua_duyet_count", "wort_l_thang_nay", "ferment_du_ngay_hl",
    "ferment_chua_du_hl", "me_nau_luy_ke_nam", "wort_l_luy_ke_nam",
)

# Số chỉ tiêu QC FAIL theo CÔNG ĐOẠN sản xuất (yêu cầu người dùng 2026-12-12) — map
# QualityResult.scope_type sang đúng 4 công đoạn người dùng nêu (Nấu/Lên men/Lọc/Chiết). Bỏ qua
# scope_type "lot" (QC nguyên vật liệu, không phải công đoạn sản xuất) và "work_order" (không
# thuộc 4 công đoạn được hỏi) — mirror _SCOPE_MODELS ở trên nhưng CHỈ lấy 4 khoá liên quan.
QC_FAIL_STAGE_LABELS = {"nau": "Nấu", "len_men": "Lên men", "loc": "Lọc", "chiet": "Chiết"}
_QC_FAIL_SCOPE_TO_STAGE = {
    "batch": "nau", "batch_tank": "len_men", "batch_filter_lot": "loc", "batch_pack_lot": "chiet",
}


def _qc_fail_by_stage(db: Session, now_local) -> dict:
    """Đếm số BẢN GHI QualityResult.status=FAIL theo từng công đoạn, theo TỪNG THÁNG 1→12 của
    năm hiện tại + tổng lũy kế năm (yêu cầu người dùng 2026-12-12: "biểu đồ từ tháng 1 đến tháng
    12... cột cuối cùng là lũy kế") — đây là ĐẾM SỰ KIỆN (mỗi lần 1 chỉ tiêu được chấm FAIL tính
    1, kể cả cùng 1 lô/chỉ tiêu bị FAIL nhiều lần qua các lần đo khác nhau), KHÁC với
    qc_attention_alerts()'s fail_param_count (đếm theo chỉ tiêu ĐANG fail ở GIÁ TRỊ MỚI NHẤT,
    không theo thời gian) — 2 khái niệm phục vụ 2 mục đích khác nhau (cảnh báo đang mở vs xu
    hướng chất lượng theo thời gian), không thay thế cho nhau."""
    rows = db.execute(select(QualityResult.scope_type, QualityResult.recorded_at).where(
        QualityResult.status == ResultStatus.FAIL.value,
        QualityResult.scope_type.in_(_QC_FAIL_SCOPE_TO_STAGE.keys()),
    )).all()
    by_month = [{k: 0 for k in QC_FAIL_STAGE_LABELS} for _ in range(12)]
    nam = {k: 0 for k in QC_FAIL_STAGE_LABELS}
    for scope_type, recorded_at in rows:
        ld = _local_date(recorded_at)
        if not ld or ld.year != now_local.year:
            continue
        stage = _QC_FAIL_SCOPE_TO_STAGE[scope_type]
        nam[stage] += 1
        by_month[ld.month - 1][stage] += 1
    return {"by_month": by_month, "nam": nam}


def _qty_l(value: Optional[float], uom: Optional[str]) -> float:
    """Quy đổi 1 giá trị về LÍT theo đúng `uom` của chính bản ghi đó — mirror
    production_reports.py::monthly_production_overview (dữ liệu thật BatchExecution.uom đang là
    "hl", ~149 hl/mẻ). Không giả định mọi mẻ cùng đơn vị — luôn đọc uom riêng của từng dòng."""
    from .production_reports import L_PER_HL
    return (value or 0.0) * (L_PER_HL if (uom or "").strip().lower() == "hl" else 1.0)


def _brewhouse_yield_by_month(db: Session, now_local) -> dict:
    """Hiệu suất thu hồi dịch nấu (Brewhouse Yield %) = tổng actual_qty / tổng planned_qty (quy
    đổi cùng về lít theo uom từng mẻ, xem _qty_l) — CHỈ tính mẻ ĐÃ CÓ actual_qty (đã kết thúc
    nấu, actual_qty NULL nghĩa là mẻ đang chạy/chưa ghi nhận, không phải hao hụt 100%), theo
    THÁNG 1→12 (nhóm theo start_at, mirror monthly_production_overview) + lũy kế năm (yêu cầu
    người dùng 2026-12-13, mục 1 — KPI số 1 của bộ phận nấu theo chuẩn ngành bia, chưa có chỉ
    tiêu nào trước đây đo HIỆU SUẤT thu hồi, chỉ có sản lượng tuyệt đối)."""
    rows = db.execute(select(BatchExecution.start_at, BatchExecution.planned_qty,
                             BatchExecution.actual_qty, BatchExecution.uom).where(
        BatchExecution.actual_qty.isnot(None), BatchExecution.planned_qty > 0,
    )).all()
    planned_by_month = [0.0] * 12
    actual_by_month = [0.0] * 12
    planned_nam = actual_nam = 0.0
    for start_at, planned_qty, actual_qty, uom in rows:
        ld = _local_date(start_at)
        if not ld or ld.year != now_local.year:
            continue
        p_l, a_l = _qty_l(planned_qty, uom), _qty_l(actual_qty, uom)
        planned_by_month[ld.month - 1] += p_l
        actual_by_month[ld.month - 1] += a_l
        planned_nam += p_l
        actual_nam += a_l

    def _pct(planned, actual):
        return round(actual / planned * 100, 1) if planned else None

    return {
        "by_month": [_pct(planned_by_month[i], actual_by_month[i]) for i in range(12)],
        "nam": _pct(planned_nam, actual_nam),
    }


def _stage_loss_funnel(db: Session, now_local, wort_l_by_month: list, wort_l_nam: float) -> dict:
    """Hao hụt lũy kế qua từng công đoạn (Nấu → Lên men → Lọc → Chiết), tính theo MẶT BẰNG KHỐI
    LƯỢNG THEO KỲ (period mass-balance: tổng V vào/ra mỗi công đoạn TRONG CÙNG THÁNG/NĂM — KHÔNG
    truy theo từng lô vật lý, vì độ trễ nấu→lên men→lọc→chiết (nhiều ngày tới vài tuần) khiến
    truy lô-theo-lô không khả thi ở quy mô tháng; đây là cách tính hao hụt chuẩn ngành bia khi
    không dựng được đồ thị phả hệ đầy đủ theo thời gian thực). Mốc ngày mỗi công đoạn mirror
    ĐÚNG monthly_production_overview (Lọc→ended_at, Chiết→pack_date), riêng Lên men (BatchTank)
    dùng created_at (mốc duy nhất sẵn có — lúc gộp mẻ vào tank). Đơn vị thống nhất LÍT (yêu cầu
    người dùng 2026-12-13, mục 2 — "hao hụt ở khâu nào nhiều nhất")."""
    tank_by_month = [0.0] * 12
    tank_nam = 0.0
    for created_at, volume_hl in db.execute(select(BatchTank.created_at, BatchTank.volume_hl)).all():
        ld = _local_date(created_at)
        if ld and ld.year == now_local.year:
            v_l = (volume_hl or 0.0) * 100.0
            tank_by_month[ld.month - 1] += v_l
            tank_nam += v_l

    filter_by_month = [0.0] * 12
    filter_nam = 0.0
    for ended_at, volume_hl in db.execute(select(BatchFilterLot.ended_at, BatchFilterLot.volume_hl)).all():
        ld = _local_date(ended_at)
        if ld and ld.year == now_local.year:
            v_l = (volume_hl or 0.0) * 100.0
            filter_by_month[ld.month - 1] += v_l
            filter_nam += v_l

    pack_by_month = [0.0] * 12
    pack_nam = 0.0
    for pack_date, qty in db.execute(select(BatchPackLot.pack_date, BatchPackLot.qty)).all():
        ld = _local_date(pack_date)
        if ld and ld.year == now_local.year:
            pack_by_month[ld.month - 1] += qty or 0.0
            pack_nam += qty or 0.0

    def _row(wort, tank, filt, pack):
        return {
            "wort_l": round(wort, 1), "tank_in_l": round(tank, 1),
            "filter_out_l": round(filt, 1), "pack_l": round(pack, 1),
            "hao_hut_len_men_pct": round((wort - tank) / wort * 100, 1) if wort else None,
            "hao_hut_loc_pct": round((tank - filt) / tank * 100, 1) if tank else None,
            "hao_hut_chiet_pct": round((filt - pack) / filt * 100, 1) if filt else None,
            "hao_hut_tong_pct": round((wort - pack) / wort * 100, 1) if wort else None,
        }

    return {
        "by_month": [_row(wort_l_by_month[i], tank_by_month[i], filter_by_month[i], pack_by_month[i])
                     for i in range(12)],
        "nam": _row(wort_l_nam, tank_nam, filter_nam, pack_nam),
    }


# Mốc ngày dùng để quy mẻ/tank/lô về đúng THÁNG trong _first_pass_quality_rate — mirror ĐÚNG
# monthly_production_overview (Nấu→start_at, Lọc→ended_at, Chiết→pack_date); Lên men
# (BatchTank) dùng created_at — mirror _stage_loss_funnel ở trên (cùng 1 quy ước cho cả 2 hàm).
_STAGE_DATE_ATTR = {"batch": "start_at", "batch_tank": "created_at",
                    "batch_filter_lot": "ended_at", "batch_pack_lot": "pack_date"}


def _first_pass_quality_rate(db: Session, now_local) -> dict:
    """Tỷ lệ % LÔ đạt TẤT CẢ chỉ tiêu ngay từ lần đo đầu — First-Pass Quality Rate theo chuẩn
    ngành bia (yêu cầu người dùng 2026-12-13, mục 3). Khác _qc_fail_by_stage (đếm SỰ KIỆN fail):
    ở đây đếm theo LÔ — mẫu số là số lô ĐÃ CÓ kết quả QC (PASS/FAIL, bỏ PENDING = chưa đo xong)
    được tạo trong kỳ, tử số là trong đó bao nhiêu lô KHÔNG dính FAIL nào (dù chỉ 1 chỉ tiêu).
    Kỳ tính theo mốc ngày riêng của CHÍNH lô đó (_STAGE_DATE_ATTR), không theo recorded_at của
    QualityResult — để khớp đúng "lô sản xuất trong tháng X" như các báo cáo sản lượng khác."""
    rows = db.execute(select(QualityResult.scope_type, QualityResult.scope_id, QualityResult.status).where(
        QualityResult.scope_type.in_(_QC_FAIL_SCOPE_TO_STAGE.keys()),
        QualityResult.status.in_((ResultStatus.PASS.value, ResultStatus.FAIL.value)),
    )).all()
    has_fail: dict[tuple[str, str], bool] = {}
    for scope_type, scope_id, status in rows:
        key = (scope_type, scope_id)
        has_fail[key] = has_fail.get(key, False) or status == ResultStatus.FAIL.value

    ids_by_scope: dict[str, list[str]] = {}
    for scope_type, scope_id in has_fail:
        ids_by_scope.setdefault(scope_type, []).append(scope_id)

    lot_date: dict[tuple[str, str], date] = {}
    for scope_type, ids in ids_by_scope.items():
        model = _SCOPE_MODELS[scope_type]
        pk_col = getattr(model, _SCOPE_PK_ATTR[scope_type])
        date_col = getattr(model, _STAGE_DATE_ATTR[scope_type])
        for scope_id, dt in db.execute(select(pk_col, date_col).where(pk_col.in_(ids))).all():
            ld = _local_date(dt)
            if ld:
                lot_date[(scope_type, scope_id)] = ld

    by_month = [{k: {"tested": 0, "ok": 0} for k in QC_FAIL_STAGE_LABELS} for _ in range(12)]
    nam = {k: {"tested": 0, "ok": 0} for k in QC_FAIL_STAGE_LABELS}
    for key, failed in has_fail.items():
        ld = lot_date.get(key)
        if not ld or ld.year != now_local.year:
            continue
        stage = _QC_FAIL_SCOPE_TO_STAGE[key[0]]
        nam[stage]["tested"] += 1
        by_month[ld.month - 1][stage]["tested"] += 1
        if not failed:
            nam[stage]["ok"] += 1
            by_month[ld.month - 1][stage]["ok"] += 1

    def _pct(d):
        return {k: (round(v["ok"] / v["tested"] * 100, 1) if v["tested"] else None) for k, v in d.items()}

    return {"by_month": [_pct(m) for m in by_month], "nam": _pct(nam)}


def company_overview() -> dict:
    """Tổng hợp số liệu CẢ NHIỀU NHÀ MÁY trong 1 lần gọi — màn hình DUY NHẤT trong toàn hệ
    thống đọc nhiều hơn 1 database cùng lúc (mọi màn hình khác chỉ đọc đúng 1 DB theo nhà máy
    đang chọn của phiên làm việc, xem security.py/database.py::sessionmaker_for_site). Dùng
    thẳng sessionmaker của TỪNG nhà máy trong site_registry — không phụ thuộc nhà máy đang
    chọn của người gọi (đây là lý do hàm này KHÔNG nhận tham số `db` như các hàm khác trong
    module). Yêu cầu người dùng 2026-12-12: "làm 1 dashboard tổng hợp cả 2 nhà máy".

    Mỗi chỉ tiêu TÁI DÙNG đúng hàm/field đã có, không viết logic nghiệp vụ mới (tránh tính ra
    số khác với số đang hiện ở Tổng quan từng nhà máy):
    - Mẻ nấu (tháng này) + Tank đang dùng/Tổng: production_summary() (me_nau.trong_thang,
      tank_len_men.dang_su_dung/.total).
    - Cảnh báo QC / Hold / Deviation: qc_attention_alerts() — lọc Y HỆT VIEWS.dashboard phía
      frontend (fail_param_count>0 / "on_hold" kèm fail>0 / "deviation" trong reasons).
    - Đã chiết chưa duyệt: bottled_not_approved_report().total.
    - Tổng dịch nấu (tháng này): BatchExecution.actual_qty, mốc start_at — mirror
      production_reports.py::monthly_production_overview (cùng field, cùng ý nghĩa "dịch nấu").
    - Lên men đủ ngày/chưa đủ ngày (hl): list_tanks_out() — CHỈ tank đang đúng nghĩa lên men
      (status len_men/cho_loc, mirror _batch_tank_len_men_counts), so days_elapsed với
      ferment_days_std đã tính sẵn ở _tank_out(), cộng on_hand (đã là hl, không tự quy đổi).

    1 nhà máy lỗi (mất kết nối/CSDL) KHÔNG làm hỏng cả trang — item của nhà máy đó trả
    `ok: False` kèm lý do, các nhà máy còn lại vẫn tính bình thường, cộng vào tổng."""
    from .. import site_registry
    from .batch_pipeline import list_tanks_out
    from .production_reports import monthly_production_overview

    sites_out = []
    for entry in site_registry.registry().values():
        db = entry.sessionmaker()
        try:
            summary = production_summary(db)
            alerts = qc_attention_alerts(db)
            items = alerts["items"]
            qc_fail = sum(1 for it in items if it["fail_param_count"] > 0)
            hold = sum(1 for it in items if "on_hold" in it["reasons"] and it["fail_param_count"] > 0)
            deviation = sum(1 for it in items if "deviation" in it["reasons"])
            bna_total = bottled_not_approved_report(db)["total"]

            # Mẻ nấu/dịch nấu theo THÁNG 1→12 + lũy kế năm (yêu cầu người dùng 2026-12-12: "biểu
            # đồ từ tháng 1 đến tháng 12... cột cuối cùng là lũy kế") — TÁI DÙNG NGUYÊN
            # monthly_production_overview() (đúng report "BC tổng quan theo tháng" đã có từ
            # 2026-12-10), không tự tính lại bằng vòng lặp riêng — tránh ra 2 số liệu "mẻ nấu"/
            # "dịch nấu" khác nhau giữa 2 màn hình.
            now_local = _local_date(utcnow())
            monthly = monthly_production_overview(db, now_local.year)
            me_nau_by_month = [it["batch_count"] for it in monthly["items"]]
            wort_l_by_month = [it["wort_l"] for it in monthly["items"]]
            wort_l = monthly["items"][now_local.month - 1]["wort_l"]
            me_nau_nam = monthly["total"]["batch_count"]
            wort_l_nam = monthly["total"]["wort_l"]

            # list_tanks_out trả TOÀN BỘ dòng BatchTank lịch sử (nhiều dòng/1 tank vật lý qua
            # nhiều đợt lên men) — PHẢI khử trùng lặp về đúng dòng MỚI NHẤT/mã tank trước khi
            # cộng lít, mirror ĐÚNG _batch_tank_len_men_counts (sort theo created_at GIẢM DẦN,
            # setdefault giữ dòng gặp ĐẦU TIÊN = mới nhất) — thiếu bước này sẽ cộng trùng lít
            # của tank đã qua nhiều đợt, ra số lớn hơn thật (bug phát hiện lúc kiểm thử sống
            # 2026-12-12: 1 tank "đang dùng" nhưng tổng lít đủ+chưa đủ ngày > thể tích 1 tank).
            tanks = list_tanks_out(db)
            latest_by_tank_lm: dict[str, dict] = {}
            for t in tanks:
                if t["tank_lm"]:
                    latest_by_tank_lm.setdefault(t["tank_lm"], t)
            ferment_tanks = [t for t in latest_by_tank_lm.values() if t["status"] in ("len_men", "cho_loc")]
            du_ngay_hl = sum(
                t["on_hand"] or 0.0 for t in ferment_tanks
                if t["days_elapsed"] is not None and t["ferment_days_std"] is not None
                and t["days_elapsed"] >= t["ferment_days_std"]
            )
            tong_ferment_hl = sum(t["on_hand"] or 0.0 for t in ferment_tanks)
            qc_fail_stage = _qc_fail_by_stage(db, now_local)
            yield_stage = _brewhouse_yield_by_month(db, now_local)
            loss_stage = _stage_loss_funnel(db, now_local, wort_l_by_month, wort_l_nam)
            first_pass = _first_pass_quality_rate(db, now_local)

            sites_out.append({
                "code": entry.code, "label": entry.label, "ok": True,
                "me_nau_thang_nay": summary["me_nau"]["trong_thang"],
                "tank_dang_dung": summary["tank_len_men"]["dang_su_dung"],
                "tank_tong": summary["tank_len_men"]["total"],
                "qc_fail_count": qc_fail, "hold_count": hold, "deviation_count": deviation,
                "chua_duyet_count": bna_total,
                "wort_l_thang_nay": round(wort_l, 1),
                "ferment_du_ngay_hl": round(du_ngay_hl, 1),
                "ferment_chua_du_hl": round(tong_ferment_hl - du_ngay_hl, 1),
                "me_nau_luy_ke_nam": me_nau_nam,
                "wort_l_luy_ke_nam": round(wort_l_nam, 1),
                "me_nau_by_month": me_nau_by_month,
                "wort_l_by_month": wort_l_by_month,
                "qc_fail_by_stage_nam": qc_fail_stage["nam"],
                "qc_fail_by_stage_by_month": qc_fail_stage["by_month"],
                "brewhouse_yield_by_month": yield_stage["by_month"],
                "brewhouse_yield_nam": yield_stage["nam"],
                "stage_loss_by_month": loss_stage["by_month"],
                "stage_loss_nam": loss_stage["nam"],
                "first_pass_by_month": first_pass["by_month"],
                "first_pass_nam": first_pass["nam"],
            })
        except Exception as exc:
            sites_out.append({"code": entry.code, "label": entry.label, "ok": False, "error": str(exc)})
        finally:
            db.close()

    totals = {f: 0 for f in _COMPANY_OVERVIEW_NUMERIC_FIELDS}
    for s in sites_out:
        if not s["ok"]:
            continue
        for f in _COMPANY_OVERVIEW_NUMERIC_FIELDS:
            totals[f] += s[f]
    return {"sites": sites_out, "totals": totals}
