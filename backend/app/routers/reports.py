"""Báo cáo sản xuất."""

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.orm import Session

from ..database import get_db
from ..security import User, get_current_user

router = APIRouter(prefix="/api/reports", tags=["reports"])

# Chỉ gộp các mẻ ĐÃ thực thi (đã/đang tiêu thụ) — bỏ qua mẻ chưa chạy/đã hủy để không thổi
# phồng định mức (planned mà actual≈0). Xem material_norm() bên dưới.
_MATERIAL_NORM_EXECUTED_STATES = {"running", "held", "completed", "closed"}


# ---- BC định mức NVL: gộp định mức (đã scale theo SL kế hoạch) ↔ thực tế tiêu thụ theo vật
# tư qua nhiều mẻ (Mẻ sản xuất/BatchExecution) ----
@router.get("/material-norm")
def material_norm(days: int = 90, product_id: str = None, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    from ..common import utcnow
    from ..models.batches import BatchExecution
    from ..models.master import Material
    from ..services import bom as bom_svc
    from sqlalchemy import select

    since = utcnow() - timedelta(days=days)
    stmt = select(BatchExecution).where(BatchExecution.created_at >= since,
                                        BatchExecution.state.in_(_MATERIAL_NORM_EXECUTED_STATES))
    if product_id:
        stmt = stmt.where(BatchExecution.product_id == product_id)
    batches = db.execute(stmt.order_by(BatchExecution.created_at)).scalars().all()

    # Gộp TRƯỚC 1 lần cho MỌI mẻ thay vì để compare_batch() tự truy vấn riêng từng mẻ (N+1: mỗi
    # mẻ lại SELECT lại toàn bộ Danh mục vật tư + 2-3 lượt genealogy/not-used riêng) — sự cố thực
    # tế 2026-11-02: báo cáo "Định mức NVL" (mặc định xem "Tất cả" = 3650 ngày) cực kỳ chậm với
    # nhiều mẻ lịch sử. Xem bom.py::_bulk_actual_and_not_used().
    batch_ids = [b.batch_id for b in batches]
    actual_by_batch, not_used_by_batch = bom_svc._bulk_actual_and_not_used(db, batch_ids)
    name_by_code = {m.code: m.name for m in db.execute(select(Material)).scalars().all()}
    # Nhóm vật tư thay thế cũng là DANH MỤC — nạp 1 lần, nếu không mỗi mẻ lại tra lại nhóm cho
    # từng dòng BOM (xem bom.py::alt_group_cache, đo được 6.784 câu material_alt_group/774 mẻ).
    alt_groups = bom_svc.alt_group_cache(db)

    agg = {}   # material_code -> {planned, actual, uom, tol, batch_ids}
    batch_rows = []
    for b in batches:
        cmp = bom_svc.compare_batch(db, b, name_by_code=name_by_code, alt_groups=alt_groups,
                                    actual=actual_by_batch.get(b.batch_id, {}),
                                    not_used=not_used_by_batch.get(b.batch_id, set()))
        if not cmp["lines"]:
            continue
        b_planned = b_actual = 0.0
        for l in cmp["lines"]:
            a = agg.setdefault(l["material_code"], {"planned": 0.0, "actual": 0.0,
                                                    "uom": l["uom"], "tol": 0.0, "batch_ids": set()})
            a["planned"] += l["planned"]
            a["actual"] += l["actual"]
            a["tol"] = max(a["tol"], l.get("tol_pct", 0) or 0)
            a["batch_ids"].add(b.batch_id)
            b_planned += l["planned"]
            b_actual += l["actual"]
        batch_rows.append({"batch_code": b.batch_code, "state": b.state,
                           "planned_qty": b.planned_qty, "uom": b.uom,
                           "planned_total": round(b_planned, 4), "actual_total": round(b_actual, 4)})

    materials = []
    for code, a in agg.items():
        planned = round(a["planned"], 4)
        actual = round(a["actual"], 4)
        # Dùng cùng quy ước dung sai theo vật tư như đối chiếu chi tiết mẻ.
        diff, pct, status = bom_svc._classify(planned, actual, a["tol"])
        materials.append({"material_code": code, "uom": a["uom"], "batches": len(a["batch_ids"]),
                          "tol_pct": a["tol"], "planned": planned, "actual": actual,
                          "diff": diff, "pct": pct, "status": status})
    materials.sort(key=lambda x: abs(x["pct"]), reverse=True)
    return {"days": days, "batch_count": len(batch_rows), "materials": materials,
            "batches": batch_rows}


# ---- Báo cáo sản lượng chiết (lon/keg) thật từ CSDL SCADA ngoài (SqlConnection.purpose theo
# nhà máy — xem services/filling_external.py::SITE_PURPOSE) ----
@router.get("/filling-bounds")
def filling_bounds(site: str = "dm", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import filling_external
    return filling_external.data_bounds(db, site)


@router.get("/filling-realtime")
def filling_realtime(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Trạng thái tức thời máy chiết lon 30K (bảng 30K_Realtime, cùng kết nối purpose="filling")."""
    from ..services import filling_external
    return filling_external.filling_realtime_status(db)


@router.get("/brewhouse-realtime")
def brewhouse_realtime(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Trạng thái tức thời nồi gạo (bảng Brewhouse_Realtime, ID=1, cùng kết nối purpose="filling")."""
    from ..services import brewhouse_external
    return brewhouse_external.rice_cooker_realtime_status(db)


@router.get("/brewhouse-overview")
def brewhouse_overview(site: str = "dm", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Trạng thái tức thời TOÀN BỘ thiết bị hệ nấu (nồi gạo + 2 dây nấu), 1 lượt duy nhất."""
    from ..services import brewhouse_external
    return brewhouse_external.brewhouse_overview(db, site)


# ---- BC log từng bước hệ nấu (tự ghi khi chuyển bước/về Idle, xem services/brewhouse_log.py)
# + tổng phút mỗi nồi theo oder/batch/year — yêu cầu người dùng 2026-11-01 ----
@router.get("/brewhouse-step-log")
def brewhouse_step_log_report(ba_year: int = None, ba_order_no: str = None, ba_batch_no: str = None,
                              equipment_id: int = None, days: int = 3650, beer_type_recno: int = None,
                              db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import brewhouse_log
    return brewhouse_log.step_log_report(db, ba_year, ba_order_no, ba_batch_no, equipment_id, days,
                                         beer_type_recno)


# ---- BC chu kỳ TOÀN BỘ hệ nấu: Nồi gạo bắt đầu -> Nồi lắng xoáy kết thúc, cùng oder/batch/year
# — "từ lúc vào nguyên liệu đến kết thúc chiếm bao nhiêu thời gian" — yêu cầu người dùng 2026-11-01 ----
@router.get("/brewhouse-cycle")
def brewhouse_cycle_report(ba_year: int = None, ba_order_no: str = None, ba_batch_no: str = None,
                           days: int = 3650, beer_type_recno: int = None, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    from ..services import brewhouse_log
    return brewhouse_log.brew_cycle_report(db, ba_year, ba_order_no, ba_batch_no, days, beer_type_recno)


@router.get("/filling-report")
def filling_report(date_from: datetime = None, date_to: datetime = None, site: str = "dm",
                   db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import filling_external
    if not date_from or not date_to:
        # Mặc định: đúng 1 ngày gần nhất có dữ liệu — Ca 1 (06h) của ngày đó tới Ca 3 (06h ngày kế).
        bounds = filling_external.data_bounds(db, site)
        ref_day = datetime.fromisoformat(bounds["max_date"])
        date_from = date_from or ref_day.replace(hour=filling_external.SHIFT_ANCHOR_HOUR, minute=0, second=0)
        date_to = date_to or (date_from + timedelta(hours=24))
    return filling_external.filling_report(db, date_from, date_to, site)


# ---- Tổng hợp cho Tổng quan (dashboard): lệnh/mẻ nấu-lọc-chiết + sản lượng chiết lon/keg ----
@router.get("/dashboard-summary")
def dashboard_summary(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return dashboard_svc.production_summary(db)


@router.get("/qc-attention-alerts")
def qc_attention_alerts(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return dashboard_svc.qc_attention_alerts(db)


# "Tổng hợp 2 nhà máy" — màn hình DUY NHẤT đọc nhiều hơn 1 database cùng lúc (xem
# dashboard_svc.company_overview) — KHÔNG dùng `db`/get_db (luôn chỉ bind đúng 1 nhà máy theo
# phiên đang chọn), tự lấy session riêng cho từng nhà máy trong site_registry.
@router.get("/company-overview")
def company_overview(user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return dashboard_svc.company_overview()


@router.get("/company-filling-report")
def company_filling_report(user: User = Depends(get_current_user)):
    """Sản lượng chiết CẢ nhiều nhà máy (lon Đông Mai + keg Hạ Long...), mỗi nhà máy tự mở đúng
    session CỦA NÓ (sql_connection purpose="filling_*" nằm trong CHÍNH database nhà máy đó,
    không tra được bằng session của nhà máy khác) — KHÔNG thể tái dùng /filling-report thẳng
    cho nhà máy không phải site đang chọn của phiên gọi (xem company_overview)."""
    from .. import site_registry
    from ..services import filling_external
    # mã site trong site_registry ("default"/"hl") KHÁC mã site báo cáo external SCADA
    # ("dm"/"hl") — mirror frontend: current_site === "hl" ? "hl" : "dm".
    out = []
    for entry in site_registry.registry().values():
        report_site = "hl" if entry.code == "hl" else "dm"
        db = entry.sessionmaker()
        try:
            bounds = filling_external.data_bounds(db, report_site)
            ref_day = datetime.fromisoformat(bounds["max_date"])
            date_from = ref_day.replace(hour=filling_external.SHIFT_ANCHOR_HOUR, minute=0, second=0)
            date_to = date_from + timedelta(hours=24)
            # CHỈ gọi filling_report() 1 LẦN/nhà máy (khoảng CẢ NĂM, bao trùm cả tháng lẫn ngày
            # gần nhất) — suy ra ngày/tháng/năm từ CÙNG 1 kết quả bằng
            # period_totals_from_shifts(), KHÔNG gọi lại CSDL SCADA ngoài 3 lần/nhà máy (mỗi lần
            # qua WAN, sự cố thực tế 2026-12-12: gọi 3 lần/nhà máy làm trang mất 30-40 giây).
            year_start = ref_day.replace(
                month=1, day=1, hour=filling_external.SHIFT_ANCHOR_HOUR, minute=0, second=0, microsecond=0)
            report_year = filling_external.filling_report(db, year_start, date_to, report_site)
            periods = filling_external.period_totals_from_shifts(report_year, ref_day)
            out.append({"code": entry.code, "label": entry.label, "report_site": report_site,
                       "ok": True, "report": periods["report"],
                       "luy_ke_thang": periods["luy_ke_thang"], "luy_ke_nam": periods["luy_ke_nam"],
                       "by_month": periods["by_month"]})
        except Exception as exc:
            out.append({"code": entry.code, "label": entry.label, "report_site": report_site,
                       "ok": False, "error": str(exc)})
        finally:
            db.close()
    return {"sites": out}


@router.get("/overdue-action-alerts")
def overdue_action_alerts(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return dashboard_svc.overdue_action_alerts(db)


@router.get("/low-yield-filter-alerts")
def low_yield_filter_alerts(days: int = 5, limit: int = 5, db: Session = Depends(get_db),
                            user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return dashboard_svc.low_yield_filter_alerts(db, days, limit)


@router.get("/bottled-not-approved")
def bottled_not_approved(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return dashboard_svc.bottled_not_approved_report(db)


# ---- BC hệ lọc: mỗi dòng = 1 MẺ LỌC (cộng dồn qua nhiều lô lọc nếu có), kèm phối hay không,
# tank lên men/thành phẩm, ngày lọc, sản lượng, loại bia — yêu cầu người dùng 2026-10-01 ----
@router.get("/filter-production")
def filter_production_report(days: int = 3650, date_from: str = None, date_to: str = None,
                             db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return {"items": dashboard_svc.filter_production_report(db, days, date_from, date_to)}


@router.get("/filter-production/export")
def filter_production_report_export(days: int = 3650, date_from: str = None, date_to: str = None,
                                     db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    content = dashboard_svc.export_filter_production_xlsx(db, days, date_from, date_to)
    fname = f"bao_cao_he_loc_{datetime.now():%Y%m%d_%H%M}.xlsx"
    return Response(content=content,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---- BC hiệu suất hệ lọc theo tháng: % thời gian lọc/không lọc + tổng lít dịch lọc — yêu cầu
# người dùng 2026-11-11 ----
@router.get("/filter-line-utilization")
def filter_line_utilization_report(year: int = None, month: int = None, date_from: str = None,
                                   date_to: str = None, db: Session = Depends(get_db),
                                   user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return dashboard_svc.filter_line_utilization_report(db, year, month, date_from, date_to)


# ---- BC dây chuyền chiết: Gantt/timeline giờ chiết/không chiết theo từng dây chuyền đóng gói,
# kèm Số lần chiết (số lô chiết) + Tổng thời gian đã chiết — yêu cầu người dùng 2026-10-21 ----
@router.get("/pack-line-gantt")
def pack_line_gantt_report(days: int = 3650, date_from: str = None, date_to: str = None,
                           db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import dashboard as dashboard_svc
    return dashboard_svc.pack_line_gantt_report(db, days, date_from, date_to)


# ---- BC "Trạng thái máy chiết 30K theo thời gian" (1=đang chiết, 2=đang CIP) — THÊM, không
# thay, BC dây chuyền chiết ở trên (vẫn giữ nguyên theo ca xác nhận) — yêu cầu người dùng
# 2026-11-13. Chỉ có dữ liệu từ lúc tác vụ ghi log (services/filling_log.py) được bật. ----
@router.get("/filling-status-log")
def filling_status_log_report(days: int = 30, date_from: str = None, date_to: str = None,
                              db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import filling_log
    return filling_log.filling_status_log_report(db, days, date_from, date_to)


# ---- Port từ phần mềm QLSX cũ (dma.biahalong.com:88 › Báo cáo sản xuất) — yêu cầu người dùng
# 2026-11-05: "xem mục báo cáo sản xuất của phần mềm cũ, tạo cho tôi các báo cáo như vậy, bỏ qua
# hồ sơ điện tử". Nhóm A — BC sản lượng ----
@router.get("/pack-output-by-category")
def pack_output_by_category_report(year: int, month: int, group_by: str = "category",
                                   db: Session = Depends(get_db),
                                   user: User = Depends(get_current_user)):
    from ..services import production_reports
    return production_reports.pack_output_by_category(db, year, month, group_by)


@router.get("/pack-output-cumulative")
def pack_output_cumulative_report(as_of: str = None, db: Session = Depends(get_db),
                                  user: User = Depends(get_current_user)):
    from datetime import date as date_cls
    from ..services import production_reports
    d = date_cls.fromisoformat(as_of) if as_of else date_cls.today()
    return production_reports.pack_output_cumulative(db, d)


@router.get("/brew-volume-by-product")
def brew_volume_by_product_report(year: int, month: int, db: Session = Depends(get_db),
                                  user: User = Depends(get_current_user)):
    from ..services import production_reports
    return production_reports.brew_volume_by_product(db, year, month)


@router.get("/monthly-production-overview")
def monthly_production_overview_report(year: int, db: Session = Depends(get_db),
                                       user: User = Depends(get_current_user)):
    from ..services import production_reports
    return production_reports.monthly_production_overview(db, year)


# ---- BC Tank lên men (quay vòng) — yêu cầu người dùng 2026-11-12: "Làm cho tôi 1 báo cáo về
# tank lên men như file excel bạn làm, tank lên men thể hiện cả dung tích nhé" ----
@router.get("/tank-rotation")
def tank_rotation_report_endpoint(date_from: str = None, date_to: str = None,
                                  db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import production_reports
    return production_reports.tank_rotation_report(db, date_from, date_to)


def _qc_date_bounds(date_from: str = None, date_to: str = None):
    from datetime import date as date_cls, timezone
    df = datetime.combine(date_cls.fromisoformat(date_from), datetime.min.time(), tzinfo=timezone.utc) \
        if date_from else None
    dt = datetime.combine(date_cls.fromisoformat(date_to), datetime.min.time(), tzinfo=timezone.utc) \
        + timedelta(days=1) - timedelta(seconds=1) if date_to else None
    return df, dt


# ---- Nhóm C — KCS thống kê ----
@router.get("/qc-min-max-avg")
def qc_min_max_avg_report(scope_type: str = None, date_from: str = None, date_to: str = None,
                          db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import qc_stat_reports
    df, dt = _qc_date_bounds(date_from, date_to)
    return qc_stat_reports.qc_min_max_avg(db, scope_type, df, dt)


@router.get("/qc-analysis-count")
def qc_analysis_count_report(scope_type: str = None, date_from: str = None, date_to: str = None,
                             db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from ..services import qc_stat_reports
    df, dt = _qc_date_bounds(date_from, date_to)
    return qc_stat_reports.qc_analysis_count(db, scope_type, df, dt)


# ---- Nhóm D — BC hiệu suất ----
@router.get("/monthly-yield-detail")
def monthly_yield_detail_report(year: int, month: int, db: Session = Depends(get_db),
                                user: User = Depends(get_current_user)):
    from ..services import yield_reports
    return yield_reports.monthly_yield_detail(db, year, month)


@router.get("/overall-yield-and-norms")
def overall_yield_and_norms_report(year: int, month: int, db: Session = Depends(get_db),
                                   user: User = Depends(get_current_user)):
    from ..services import yield_reports
    return yield_reports.overall_yield_and_norms_report(db, year, month)


