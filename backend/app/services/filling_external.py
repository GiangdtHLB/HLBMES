"""Báo cáo sản lượng chiết (lon) lấy trực tiếp từ CSDL SCADA ngoài đã khai báo ở Tích hợp
(SqlConnection.purpose="filling") — bảng 30K_Report (Recordtime, TotalCanBySum, ...) của
dây chuyền chiết lon "30K". Chỉ đọc (SELECT).

TotalCanBySum là số lon lũy kế (cumulative totalizer, giống AED bên báo cáo năng lượng) — theo
xác nhận thực tế, đây mới là cột lũy kế đúng (TotalCan không tăng đều/đứng yên trong nhiều
giai đoạn dù dây chuyền vẫn chạy). Sản lượng trong 1 khoảng = giá trị lũy kế tại mốc cuối khoảng
trừ giá trị lũy kế tại mốc đầu khoảng.

Dữ liệu nguồn ghi khá dày (~5 phút/bản ghi) nhưng vẫn gần như không bao giờ trùng đúng giờ ranh
giới ca (06:00/14:00/22:00). Theo yêu cầu: nếu không có bản ghi đúng giờ đó, lấy bản ghi GẦN
NHẤT nhưng KHÔNG VƯỢT QUA mốc giờ đó (last-observation-carried-forward — CHỈ lấy bản ghi ở
TƯƠNG LAI khi hoàn toàn không có bản ghi nào trước mốc) — xem `nearest_value()`. Đây là ngữ
nghĩa đúng cho bộ đếm cộng dồn: giá trị "tại thời điểm T" luôn là giá trị lần đọc gần nhất
TRƯỚC T, không thể biết trước giá trị tương lai — nếu lấy bản ghi SAU mốc sẽ tính nhầm sản
lượng phát sinh sau ranh giới ca vào ca hiện tại. Vẫn kẹp hiệu số về 0 để phòng ngừa mẫu lỗi.

CẢNH BÁO KHOẢNG TRỐNG DỮ LIỆU LỚN — nếu CSDL nguồn từng ngừng ghi trong thời gian dài (VD nhiều
tháng, do PLC/lịch sử SCADA gián đoạn), LOCF sẽ phải "băng qua" khoảng trống đó, lấy 1 bản ghi
từ rất lâu trước mốc ranh giới làm giá trị so sánh — hiệu số ra sẽ SAI LỆCH RẤT LỚN (bộ đếm đã
tăng bao nhiêu trong suốt khoảng trống, ta không hề biết) chứ không phải sản lượng thật của ca
đó. `reliable_at_boundaries()` phát hiện trường hợp này: nếu bản ghi LOCF được chọn cách mốc
ranh giới quá `MAX_GAP_HOURS`, mốc đó được đánh dấu KHÔNG đáng tin — mọi ca dùng mốc đó phải trả
giá trị `None` (không đoán số) kèm cờ `data_gap`/`has_gap`, thay vì hiển thị 1 con số khổng lồ
vô nghĩa cho người dùng.

HIỆU NĂNG — chỉ fetch dữ liệu ĐÚNG 3 LẦN cho toàn bộ khoảng báo cáo (bản ghi trước mốc đầu +
mọi bản ghi nằm trong khoảng + bản ghi sau mốc cuối), rồi chọn "gần nhất" cho từng mốc ca hoàn
toàn trong Python. KHÔNG truy vấn riêng cho từng mốc ca — với khoảng ngày dài có hàng chục/trăm
mốc ca, mỗi truy vấn riêng là 1 round-trip mạng tới CSDL ngoài (thường qua WAN, độ trễ cao), làm
báo cáo chậm hẳn so với các báo cáo khác (VD năng lượng chỉ có 2 truy vấn tổng hợp).

Báo cáo theo 3 ca cố định mỗi ngày: Ca 1 06:00–14:00, Ca 2 14:00–22:00, Ca 3 22:00–06:00
(qua ngày hôm sau). Khoảng ngày người dùng chọn được LÀM TRÒN RA ranh giới ca gần nhất (không
cắt nửa ca) — vì báo cáo ca sản xuất luôn tính theo ca trọn vẹn, không theo phút lẻ.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import MetaData, Table, create_engine, func, select
from sqlalchemy.orm import Session

from ..errors import DomainError
from . import integration_connection as sqlconn_svc
from . import scada_mapping as scada_mapping_svc

FILLING_TABLE = "30K_Report"
SHIFT_ANCHOR_HOUR = 6   # Ca 1 bắt đầu 06:00
SHIFT_LENGTH_HOURS = 8
MAX_GAP_HOURS = 48  # quá ngưỡng này, coi bản ghi LOCF là không đáng tin (xem cảnh báo ở đầu file)

# Đông Mai: 1 dây "30K" (bảng 30K_Report, cột TotalCanBySum lũy kế). Hạ Long (2026-12-12): 4 dây
# chiết keg (bảng Donggoi, mỗi dây 1 cột lũy kế riêng GoodKeg_LineN — KHÔNG dùng GoodKeg_MN (theo
# máy, không theo dây) hay LN_Good_Real (xác nhận người dùng: GoodKeg_LineN mới đúng số báo cáo).
# Khác bảng/cột hẳn 30K_Report nên phải xử lý riêng (xem _filling_report_keg_lines), chứ không chỉ
# đổi kết nối như energy_external.py (ở đó Hạ Long dùng CHUNG đúng schema Energy/NameSys).
SITE_PURPOSE = {"dm": "filling", "hl": "filling_hl"}
SITE_LABELS = {"dm": "Đông Mai", "hl": "Nhà Máy Hạ Long"}
DONGGOI_TABLE = "Donggoi"
DONGGOI_LINE_COLUMNS = ["GoodKeg_Line1", "GoodKeg_Line2", "GoodKeg_Line3", "GoodKeg_Line4"]

# Ánh xạ trường chuẩn MES -> bảng/cột nguồn Realtime máy chiết 30K (xem models/scada_mapping.py
# ScadaFieldMapping) — thay REALTIME_TABLE + tên cột hardcode cũ. SITE/DOMAIN khai ở đây (không
# phải tham số hàm) vì máy chiết 30K hiện chỉ có đúng 1 nhà máy, giống FILLING_PURPOSE ở trên.
SITE = "dm"
DOMAIN = "filling_30k"

# Kiểu dữ liệu Python của từng field_key LUÔN cố định (ý nghĩa nghiệp vụ không đổi dù admin sửa
# cột nguồn trỏ tới đâu) — "last_update" bắt buộc có mặt, dùng làm cột ORDER BY lấy dòng mới nhất.
FIELD_TYPES = {
    "machine_running": "bool",
    "production_flow": "float",
    "machine_speed": "float",
    "total_product": "float",
    "total_can": "int",
    "clean_flushing": "bool",
    "rins_return_gas_channel": "bool",
    "last_update": "datetime",
}


def _cast(field_key: str, value):
    if value is None:
        return None
    t = FIELD_TYPES[field_key]
    if t == "bool":
        return bool(value)
    if t == "float":
        return float(value)
    if t == "int":
        return int(value)
    if t == "datetime":
        return value.isoformat()
    return value


def _get_filling_connection(db: Session, site: str = "dm"):
    purpose = SITE_PURPOSE.get(site)
    if not purpose:
        raise DomainError(f"Nhà máy không hợp lệ: '{site}' (chỉ hỗ trợ: {', '.join(SITE_PURPOSE)}).")
    conn = sqlconn_svc.get_connection_by_purpose(db, purpose)
    if not conn:
        label = SITE_LABELS.get(site, site)
        raise DomainError(
            f"Chưa có kết nối SQL nào được gán \"Dùng cho: Chiết (đóng gói) — {label}\" — "
            f"vào Tích hợp › Kết nối CSDL để gán (purpose=\"{purpose}\")."
        )
    return conn


def ca_number(dt: datetime) -> int:
    """Ca 1: 06h-14h, Ca 2: 14h-22h, Ca 3: 22h-06h — xác định theo giờ bắt đầu ca."""
    h = dt.hour
    if h == SHIFT_ANCHOR_HOUR:
        return 1
    if h == SHIFT_ANCHOR_HOUR + SHIFT_LENGTH_HOURS:
        return 2
    return 3


def shift_boundaries(date_from: datetime, date_to: datetime) -> list:
    """Danh sách mốc ranh giới ca (datetime) bao trọn [date_from, date_to] — mốc đầu <=
    date_from, mốc cuối >= date_to, cách nhau đúng 8 tiếng, neo tại giờ SHIFT_ANCHOR_HOUR.
    Thuần logic (không cần CSDL) để unit test độc lập."""
    anchor = date_from.replace(hour=SHIFT_ANCHOR_HOUR, minute=0, second=0, microsecond=0)
    while anchor > date_from:
        anchor -= timedelta(hours=SHIFT_LENGTH_HOURS)
    while anchor + timedelta(hours=SHIFT_LENGTH_HOURS) <= date_from:
        anchor += timedelta(hours=SHIFT_LENGTH_HOURS)
    boundaries = [anchor]
    cur = anchor
    while cur < date_to:
        cur += timedelta(hours=SHIFT_LENGTH_HOURS)
        boundaries.append(cur)
    return boundaries


def _nearest_candidate(candidates: list, target: datetime):
    """Chọn bản ghi (recordtime, value) đại diện cho thời điểm target theo đúng luật LOCF —
    logic dùng chung cho cả `nearest_value()` lẫn `nearest_gap_hours()`. Trả None nếu không có
    candidate hợp lệ nào."""
    valid = [c for c in candidates if c is not None]
    if not valid:
        return None
    before = [c for c in valid if c[0] <= target]
    if before:
        return max(before, key=lambda c: c[0])
    return min(valid, key=lambda c: c[0])


def nearest_value(candidates: list, target: datetime) -> float:
    """Chọn giá trị bộ đếm TẠI thời điểm target, trong candidates=[(recordtime, value)|None, ...].
    Ưu tiên bản ghi GẦN NHẤT nhưng KHÔNG VƯỢT QUA target (last-observation-carried-forward) —
    đúng ngữ nghĩa bộ đếm cộng dồn: giá trị bộ đếm tại 1 thời điểm luôn bằng giá trị lần đọc
    gần nhất TRƯỚC đó (không thể lấy bản ghi ở TƯƠNG LAI so với target, vì như vậy sẽ tính
    nhầm sản lượng phát sinh SAU mốc ranh giới ca vào ca hiện tại). Chỉ khi HOÀN TOÀN không có
    bản ghi nào <= target (VD target rơi trước cả bản ghi đầu tiên trong toàn bộ dữ liệu), mới
    lấy bản ghi gần nhất SAU target làm phương án dự phòng.
    Thuần logic (không cần CSDL) để unit test độc lập."""
    chosen = _nearest_candidate(candidates, target)
    if chosen is None:
        return 0.0
    return float(chosen[1] or 0)


def nearest_gap_hours(candidates: list, target: datetime):
    """Khoảng cách thời gian (giờ) giữa target và bản ghi mà `nearest_value()` sẽ chọn — dùng
    để phát hiện khi LOCF phải "băng qua" một khoảng trống dữ liệu quá lớn (xem cảnh báo ở đầu
    file). Trả None nếu không có candidate hợp lệ nào (khác với gap lớn — nghĩa là hoàn toàn
    không có dữ liệu, không phải dữ liệu ở quá xa)."""
    chosen = _nearest_candidate(candidates, target)
    if chosen is None:
        return None
    return abs((target - chosen[0]).total_seconds()) / 3600


def values_at_boundaries(candidates: list, boundaries: list) -> list:
    """Với candidates=[(recordtime, value), ...] đã gom sẵn (1 lượt fetch duy nhất), chọn giá
    trị gần nhất cho TỪNG mốc ranh giới ca. Thuần logic, không cần CSDL, để unit test độc lập."""
    return [nearest_value(candidates, b) for b in boundaries]


def reliable_at_boundaries(candidates: list, boundaries: list, max_gap_hours: float = MAX_GAP_HOURS) -> list:
    """Với mỗi mốc trong boundaries, True nếu bản ghi LOCF được chọn cách mốc đó không quá
    max_gap_hours giờ. False nghĩa là phải băng qua 1 khoảng trống dữ liệu lớn — hiệu số dùng
    giá trị tại mốc này KHÔNG đáng tin (xem cảnh báo ở đầu file). Không có candidate nào (gap=
    None) vẫn coi là "đáng tin" — đó là trường hợp hoàn toàn thiếu dữ liệu đã có xử lý riêng
    (trả về 0), khác với trường hợp có dữ liệu nhưng ở quá xa mốc."""
    gaps = [nearest_gap_hours(candidates, b) for b in boundaries]
    return [g is None or g <= max_gap_hours for g in gaps]


def _fetch_candidates(engine, conn_name: str, table_name: str, value_col: str, boundaries: list) -> list:
    """3 truy vấn (trước mốc đầu/trong khoảng/sau mốc cuối) cho 1 CỘT lũy kế bất kỳ của 1 bảng —
    tách ra từ filling_report() để dùng lại cho cả 30K_Report.TotalCanBySum (Đông Mai, 1 cột) lẫn
    Donggoi.GoodKeg_LineN (Hạ Long, lặp lại cho 4 cột — xem _filling_report_keg_lines)."""
    with sqlconn_svc.safe_query(conn_name):
        metadata = MetaData()
        tbl = Table(table_name, metadata, autoload_with=engine)
        col = tbl.c[value_col]
        with engine.connect() as db_conn:
            before_first = db_conn.execute(
                select(tbl.c.Recordtime, col)
                .where(tbl.c.Recordtime <= boundaries[0])
                .order_by(tbl.c.Recordtime.desc()).limit(1)
            ).first()
            in_range = db_conn.execute(
                select(tbl.c.Recordtime, col)
                .where(tbl.c.Recordtime > boundaries[0], tbl.c.Recordtime <= boundaries[-1])
                .order_by(tbl.c.Recordtime)
            ).all()
            after_last = db_conn.execute(
                select(tbl.c.Recordtime, col)
                .where(tbl.c.Recordtime > boundaries[-1])
                .order_by(tbl.c.Recordtime.asc()).limit(1)
            ).first()
    return [r for r in ([before_first] + list(in_range) + [after_last]) if r is not None]


def filling_report(db: Session, date_from: datetime, date_to: datetime, site: str = "dm") -> dict:
    if site == "hl":
        return _filling_report_keg_lines(db, date_from, date_to, site)
    conn = _get_filling_connection(db, site)
    boundaries = shift_boundaries(date_from, date_to)
    engine = create_engine(sqlconn_svc._build_url(conn), connect_args={"timeout": 4}, pool_pre_ping=False)
    try:
        candidates = _fetch_candidates(engine, conn.name, FILLING_TABLE, "TotalCanBySum", boundaries)
    finally:
        engine.dispose()

    result = aggregate_filling_values(candidates, boundaries)
    result.update({"date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
                   "connection_name": conn.name})
    return result


def period_totals_from_shifts(result: dict, ref_day: datetime) -> dict:
    """Suy ra "ngày gần nhất"/lũy kế tháng/lũy kế năm TỪ 1 LẦN GỌI filling_report() duy nhất
    (khoảng NĂM, bao trùm cả tháng lẫn ngày gần nhất) — KHÔNG gọi lại filling_report() 3 lần/nhà
    máy qua CSDL SCADA ngoài (thường qua WAN, mỗi lần ~1-2 giây, có lúc hàng chục giây khi mạng
    chậm — gọi 3 lần/nhà máy từng làm /reports/company-filling-report mất tới 30-40 giây, xem
    sự cố thực tế lúc kiểm thử 2026-12-12). `result["shifts"]` đã có đủ TỪNG ca lẻ trong khoảng
    đã gọi — chỉ cần lọc theo ngày tháng, không cần hỏi lại CSDL."""
    shifts = result["shifts"]
    day_str = ref_day.date().isoformat()
    month_prefix = ref_day.strftime("%Y-%m")

    day_shifts = [s for s in shifts if s["date"] == day_str]
    by_ca = [{"ca": ca, "label": f"Ca {ca}",
              "value": round(next((s["cans"] for s in day_shifts if s["ca"] == ca and s["cans"] is not None), 0) or 0),
              "data_gap": any(s["ca"] == ca and s["data_gap"] for s in day_shifts)} for ca in (1, 2, 3)]
    day_total = sum(c["value"] for c in by_ca)
    month_total = sum(s["cans"] or 0 for s in shifts if s["date"].startswith(month_prefix))
    # Biểu đồ Tháng 1→12 + cột lũy kế (yêu cầu người dùng 2026-12-12) — cộng dồn `cans` theo
    # THÁNG của `date` (chuỗi "yyyy-mm-dd", lấy đúng năm của ref_day, không lẫn năm khác nếu
    # khoảng fetch rộng hơn 1 năm).
    by_month = [0] * 12
    year_prefix = str(ref_day.year)
    for s in shifts:
        if s["cans"] is not None and s["date"][:4] == year_prefix:
            by_month[int(s["date"][5:7]) - 1] += s["cans"]
    return {
        "report": {"by_ca": by_ca, "total_cans": round(day_total), "has_gap": any(c["data_gap"] for c in by_ca)},
        "luy_ke_thang": round(month_total), "luy_ke_nam": result["total_cans"],
        "by_month": [round(v) for v in by_month],
    }


def _filling_report_keg_lines(db: Session, date_from: datetime, date_to: datetime, site: str) -> dict:
    """Hạ Long: 4 dây chiết keg độc lập (bảng Donggoi, mỗi dây 1 cột lũy kế GoodKeg_LineN) —
    tính sản lượng mỗi ca CHO TỪNG DÂY theo đúng thuật toán LOCF/ranh giới ca như dây 30K (Đông
    Mai), rồi CỘNG 4 dây lại theo từng ca (xác nhận người dùng 2026-12-12: "lấy tất cả good keg
    của 4 line... số tổng chính là tổng của 4 line... số keg mỗi ca tính theo giống như dây
    chuyền 30k"). Xem combine_line_shifts() về cách gộp khi 1 dây bị thiếu dữ liệu ở 1 ca."""
    conn = _get_filling_connection(db, site)
    boundaries = shift_boundaries(date_from, date_to)
    engine = create_engine(sqlconn_svc._build_url(conn), connect_args={"timeout": 4}, pool_pre_ping=False)
    try:
        per_line_shifts = [
            _shifts_from_candidates(
                _fetch_candidates(engine, conn.name, DONGGOI_TABLE, col, boundaries), boundaries)
            for col in DONGGOI_LINE_COLUMNS
        ]
    finally:
        engine.dispose()

    result = combine_line_shifts(per_line_shifts)
    result.update({"date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
                   "connection_name": conn.name})
    return result


def _shifts_from_candidates(candidates: list, boundaries: list) -> list:
    """Phần đầu (thuần, không cần CSDL) của aggregate_filling_values() — tính sản lượng từng ca
    cho ĐÚNG 1 chuỗi bộ đếm lũy kế. Tách riêng để Hạ Long gọi lại cho từng dây chiết (xem
    _filling_report_keg_lines) trước khi combine_line_shifts() gộp 4 dây lại."""
    values = values_at_boundaries(candidates, boundaries)
    reliable = reliable_at_boundaries(candidates, boundaries)

    shifts = []
    for i in range(len(boundaries) - 1):
        start, end = boundaries[i], boundaries[i + 1]
        ok = reliable[i] and reliable[i + 1]
        cans = round(max(values[i + 1] - values[i], 0.0)) if ok else None
        shifts.append({
            "date": start.date().isoformat(), "ca": ca_number(start),
            "start": start.isoformat(), "end": end.isoformat(),
            "cans": cans, "data_gap": not ok,
        })
    return shifts


def _summarize_shifts(shifts: list) -> dict:
    """Phần sau (thuần) của aggregate_filling_values() — gộp danh sách shifts (mỗi ca 1 dict
    cans/data_gap) thành total_cans/by_ca/by_day. Tách riêng để combine_line_shifts() tái dùng
    sau khi đã gộp nhiều dây chiết thành 1 bộ shifts tổng."""
    by_ca_agg: dict = {1: 0.0, 2: 0.0, 3: 0.0}
    by_ca_gap: dict = {1: False, 2: False, 3: False}
    for s in shifts:
        if s["cans"] is not None:
            by_ca_agg[s["ca"]] += s["cans"]
        if s["data_gap"]:
            by_ca_gap[s["ca"]] = True
    by_ca = [{"ca": k, "label": f"Ca {k}", "value": round(v), "data_gap": by_ca_gap[k]}
             for k, v in sorted(by_ca_agg.items())]

    by_day_agg: dict = {}
    by_day_gap: dict = {}
    for s in shifts:
        d = s["date"]
        by_day_agg.setdefault(d, {1: 0, 2: 0, 3: 0})
        by_day_gap.setdefault(d, {1: False, 2: False, 3: False})
        if s["cans"] is not None:
            by_day_agg[d][s["ca"]] = s["cans"]
        by_day_gap[d][s["ca"]] = s["data_gap"]
    by_day = [{"date": d, "ca1": v[1], "ca2": v[2], "ca3": v[3], "has_gap": any(by_day_gap[d].values())}
              for d, v in sorted(by_day_agg.items())]

    total_cans = sum(s["cans"] for s in shifts if s["cans"] is not None)
    has_gap = any(s["data_gap"] for s in shifts)

    return {
        "total_cans": round(total_cans),
        "has_gap": has_gap,
        "by_ca": by_ca, "by_day": by_day, "shifts": shifts,
    }


def aggregate_filling_values(candidates: list, boundaries: list) -> dict:
    """Phần logic thuần (không cần CSDL) của filling_report — candidates=[(recordtime, value),
    ...] đã fetch 1 lần (gộp cả trước/trong/sau khoảng). Tách riêng để unit test độc lập, giống
    aggregate_ca_values() ở energy_external.py.

    Mỗi ca chỉ tính được khi CẢ 2 mốc đầu/cuối ca đều "đáng tin" (xem `reliable_at_boundaries`)
    — nếu không, "cans" trả về None kèm cờ "data_gap": True thay vì 1 con số bịa (xem cảnh báo
    khoảng trống dữ liệu ở đầu file). total_cans/by_ca/by_day CỘNG TỪ CÁC CA (bỏ qua ca có gap)
    thay vì trừ trực tiếp 2 đầu mút — nhờ vậy 1 mốc bị gap chỉ làm mất đúng ca liên quan, không
    làm sai lệch toàn bộ khoảng báo cáo."""
    return _summarize_shifts(_shifts_from_candidates(candidates, boundaries))


def combine_line_shifts(per_line_shifts: list) -> dict:
    """Gộp shifts (đã tính riêng — xem _shifts_from_candidates) của NHIỀU dây chiết CÙNG
    boundaries thành 1 báo cáo tổng — mỗi ca: cans = TỔNG cans của mọi dây CHỈ KHI mọi dây đều
    đáng tin ở ca đó; nếu dù chỉ 1 dây bị data_gap, cả ca đó trả None (không cộng 3 dây còn lại
    rồi lờ đi dây thiếu — sẽ báo thiếu sản lượng mà không ai biết, đúng nguyên tắc "không đoán
    số" đã dùng xuyên suốt file này)."""
    combined = []
    for shifts_at_i in zip(*per_line_shifts):
        gap = any(s["data_gap"] for s in shifts_at_i)
        base = shifts_at_i[0]
        cans = None if gap else round(sum(s["cans"] for s in shifts_at_i))
        combined.append({"date": base["date"], "ca": base["ca"], "start": base["start"],
                          "end": base["end"], "cans": cans, "data_gap": gap})
    return _summarize_shifts(combined)


def resolve_field_mapping_table(mapping: dict) -> str:
    """Phần thuần (không cần CSDL/kết nối ngoài) của filling_realtime_status(): kiểm tra mapping
    (field_key -> đối tượng có .source_table, vd ScadaFieldMapping) đủ hết FIELD_TYPES và tất cả
    cùng trỏ 1 bảng nguồn duy nhất — trả về tên bảng đó, hoặc raise DomainError. Tách riêng để
    unit test độc lập (mirror _row_to_status() ở brewhouse_external.py), vì phần còn lại của hàm
    cần 1 kết nối SQL Server thật để autoload_with=engine."""
    missing = [k for k in FIELD_TYPES if k not in mapping]
    if missing:
        raise DomainError(
            "Chưa khai báo đủ ánh xạ trường cho máy chiết 30K Realtime (thiếu: " +
            ", ".join(missing) + ") — vào Tích hợp › Ánh xạ SCADA để khai báo."
        )
    tables = {m.source_table for m in mapping.values()}
    if len(tables) != 1:
        raise DomainError(
            "Các trường ánh xạ máy chiết 30K Realtime đang trỏ nhiều bảng nguồn khác nhau (" +
            ", ".join(sorted(tables)) + ") — màn Realtime chỉ đọc được 1 bảng duy nhất (lấy dòng mới nhất)."
        )
    return tables.pop()


def filling_realtime_status(db: Session) -> dict:
    """Trạng thái realtime máy chiết lon 30K — đọc 1 dòng snapshot (PLC/SCADA ghi đè liên tục)
    qua cùng kết nối purpose="filling", bảng/cột xác định bởi ánh xạ trường chuẩn MES (Tích hợp
    › Ánh xạ SCADA, xem FIELD_TYPES + services/scada_mapping.py) thay vì REALTIME_TABLE/tên cột
    hardcode cũ. Khác với filling_report() ở trên (báo cáo sản lượng theo ca, tính từ 30K_Report)
    — bảng này chỉ có giá trị tức thời hiện tại, không phải chuỗi thời gian, nên không cần LOCF/
    shift boundary như filling_report()."""
    conn = _get_filling_connection(db)
    mapping = scada_mapping_svc.field_mapping_by_key(db, SITE, DOMAIN)
    table_name = resolve_field_mapping_table(mapping)

    engine = create_engine(sqlconn_svc._build_url(conn), connect_args={"timeout": 4}, pool_pre_ping=False)
    try:
        with sqlconn_svc.safe_query(conn.name):
            metadata = MetaData()
            tbl = Table(table_name, metadata, autoload_with=engine)
            cols = {}
            for key in FIELD_TYPES:
                col_name = mapping[key].source_column
                if col_name not in tbl.c:
                    raise DomainError(
                        f"Cột nguồn \"{col_name}\" (ánh xạ cho trường \"{key}\") không tồn tại "
                        f"trong bảng {table_name} — vào Tích hợp › Ánh xạ SCADA để sửa lại."
                    )
                cols[key] = tbl.c[col_name]
            with engine.connect() as db_conn:
                row = db_conn.execute(
                    select(*cols.values()).order_by(cols["last_update"].desc()).limit(1)
                ).first()
    finally:
        engine.dispose()

    if row is None:
        return {"available": False, "connection_name": conn.name}
    values = dict(zip(cols.keys(), row))
    return {
        "available": True,
        "machine_running": _cast("machine_running", values["machine_running"]),
        "production_flow": _cast("production_flow", values["production_flow"]),
        "machine_speed": _cast("machine_speed", values["machine_speed"]),
        "total_product": _cast("total_product", values["total_product"]),
        "total_can": _cast("total_can", values["total_can"]),
        # Tráng nước nóng (CIP) / đuổi CO2 — 2 tín hiệu phụ của máy chiết 30K, cùng quy ước
        # 1=đang chạy/0=đang dừng như MachineRunning (yêu cầu người dùng 2026-10-31).
        "clean_flushing": _cast("clean_flushing", values["clean_flushing"]),
        "rins_return_gas_channel": _cast("rins_return_gas_channel", values["rins_return_gas_channel"]),
        "last_update": _cast("last_update", values["last_update"]),
        "connection_name": conn.name,
    }


def data_bounds(db: Session, site: str = "dm") -> dict:
    """Ngày nhỏ nhất/lớn nhất thật có trong bảng nguồn (30K_Report/Đông Mai, Donggoi/Hạ Long) —
    dùng làm mặc định khoảng ngày báo cáo, vì dữ liệu SCADA export có thể đã dừng từ lâu (không
    còn cập nhật tới hiện tại)."""
    conn = _get_filling_connection(db, site)
    table_name = DONGGOI_TABLE if site == "hl" else FILLING_TABLE
    engine = create_engine(sqlconn_svc._build_url(conn), connect_args={"timeout": 4}, pool_pre_ping=False)
    try:
        with sqlconn_svc.safe_query(conn.name):
            metadata = MetaData()
            tbl = Table(table_name, metadata, autoload_with=engine)
            with engine.connect() as db_conn:
                min_dt, max_dt = db_conn.execute(
                    select(func.min(tbl.c.Recordtime), func.max(tbl.c.Recordtime))
                ).one()
            return {
                "min_date": min_dt.date().isoformat() if min_dt else None,
                "max_date": max_dt.date().isoformat() if max_dt else None,
            }
    finally:
        engine.dispose()
