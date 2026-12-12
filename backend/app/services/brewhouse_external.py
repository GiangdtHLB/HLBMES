"""Realtime hệ nấu bia (nồi gạo, nồi malt, nồi lọc, nồi trung gian, nồi sôi hoa, nồi lắng xoáy,
chuyển dịch lạnh nhanh — 2 dây nấu) lấy trực tiếp từ CSDL SCADA ngoài, bảng Brewhouse_Realtime
(1 dòng/thiết bị, cột ID phân biệt — xác nhận người dùng 2026-11-01; PLC/Braumat ghi đè liên
tục). Dùng CHUNG kết nối CSDL_NL_ĐM đã khai ở Tích hợp cho máy chiết 30K (SqlConnection.purpose=
"filling" cho site mặc định "dm" — xem SITE_PURPOSE): cùng 1 server/CSDL thật, chỉ khác bảng,
không cần khai báo thêm kết nối riêng. Mirror filling_external.py::filling_realtime_status()
nhưng tách file riêng vì khác domain (Nấu, không phải Chiết đóng gói). Chỉ đọc (SELECT).

Thiết bị nào (equipment_id -> tên) + nhãn bước quy trình (step_no -> tên) của TỪNG nhà máy
(`site`) không còn hardcode ở đây — admin khai báo qua Tích hợp › Ánh xạ SCADA (xem models/
services scada_mapping.py), seed sẵn đúng giá trị Đông Mai ("dm") trong migration 4b7c2e9a1f03 —
yêu cầu người dùng 2026-12-05: "khai báo ánh xạ tại tab đó của nhà máy đông mai"."""

from __future__ import annotations

from sqlalchemy import MetaData, Table, create_engine, select
from sqlalchemy.orm import Session

from ..errors import DomainError
from . import integration_connection as sqlconn_svc
from . import scada_mapping as scada_mapping_svc

# Deployment này CHỈ phục vụ nhà máy Đông Mai hiện tại — giữ dict theo "site" (mirror
# energy_external.SITE_PURPOSE) để không phải đổi chữ ký hàm nếu sau này thêm nhà máy khác.
# "dm" -> "filling": GIỮ NGUYÊN đúng purpose đang cấu hình thật trên production (cùng kết nối
# với máy chiết 30K) — KHÔNG đổi tên token này dù trông giống domain khác, kẻo mất kết nối live.
SITE_PURPOSE = {"dm": "filling"}
SITE_LABELS = {"dm": "Đông Mai"}
DOMAIN = "brewhouse"
BREWHOUSE_TABLE = "Brewhouse_Realtime"

RICE_COOKER_EQUIPMENT_ID = 1

# EOPState (Braumat) — 1=Running, 0=Idle, 6=Hold (xác nhận người dùng 2026-10-31). Vốn từ vựng
# cố định của giao thức Braumat (không khác theo nhà máy), nên vẫn hardcode ở đây — khác với
# equipment_id/step_no (xem scada_mapping) vốn khác nhau theo cấu hình vật lý từng nhà máy.
EOP_STATE_LABELS = {1: "running", 0: "idle", 6: "hold"}

# BA_RecNo (Brewhouse_Realtime, mã công thức Braumat) -> Loại bia — xác nhận người dùng
# 2026-11-11. Chỉ Nồi gạo (ID=1) có giá trị LUÔN đáng tin cho CẢ mẻ (dùng chung 1 thiết bị cho
# mọi mẻ/dây — xem RICE_COOKER_EQUIPMENT_ID); các thiết bị khác có thể thiếu/không đồng bộ (vd
# Chuyển dịch lạnh nhanh thường NULL) nên services/brewhouse_log.py suy "Loại bia" của 1 mẻ
# (oder/batch/year) từ RecNo của dòng NỒI GẠO thuộc mẻ đó, không dùng RecNo riêng của từng thiết
# bị — yêu cầu người dùng: "chỉ cần lấy nồi gạo là thuộc mẻ đó là được".
BEER_TYPE_BY_RECNO = {
    1: "Hạ Long Idol",
    9: "Classic 16 mẻ",
    10: "Bia hơi 16 mẻ",
    11: "LowCarb",
    12: "Legend 16 mẻ",
    13: "Sapphire 16 mẻ",
}

def _get_brewhouse_connection(db: Session, site: str = "dm"):
    purpose = SITE_PURPOSE.get(site)
    if not purpose:
        raise DomainError(f"Nhà máy không hợp lệ: '{site}' (chỉ hỗ trợ: {', '.join(SITE_PURPOSE)}).")
    conn = sqlconn_svc.get_connection_by_purpose(db, purpose)
    if not conn:
        label = SITE_LABELS.get(site, site)
        raise DomainError(
            f"Chưa có kết nối SQL nào được gán \"Dùng cho: Chiết (đóng gói) — {label}\" — "
            f"vào Tích hợp › Kết nối CSDL để gán (purpose=\"{purpose}\" — dùng chung cho realtime hệ nấu)."
        )
    return conn


def _row_to_status(row, equipment_id: int, step_labels: dict) -> dict:
    eop_state = int(row.EOPState) if row.EOPState is not None else None
    step_no = int(row.NewStep) if row.NewStep is not None else None
    ba_rec_no = int(row.BA_RecNo) if getattr(row, "BA_RecNo", None) is not None else None
    return {
        "available": True,
        "equipment_id": equipment_id,
        "step_no": step_no,
        "step": step_labels.get(step_no, f"Bước {step_no}" if step_no is not None else None),
        "ba_year": int(row.BA_Year) if row.BA_Year is not None else None,
        "ba_order_no": row.BA_ONo,
        "ba_batch_no": row.BA_BNo,
        # Mã công thức (BA_RecNo) + tên Loại bia suy từ công thức — CỦA RIÊNG thiết bị này (xem
        # BEER_TYPE_BY_RECNO: chỉ Nồi gạo đáng tin cho CẢ mẻ, thiết bị khác hiện tham khảo).
        "ba_rec_no": ba_rec_no,
        "beer_type_name": BEER_TYPE_BY_RECNO.get(ba_rec_no),
        "eop_state": eop_state,
        "eop_state_label": EOP_STATE_LABELS.get(eop_state),
        "temp_actual": float(row.S_0201TET) if row.S_0201TET is not None else None,
        "temp_setpoint": float(row.SPTemp) if row.SPTemp is not None else None,
        "volume_hl": float(row.Volume) if row.Volume is not None else None,
        # Thời gian đã chạy trong bước hiện tại (phút, StTime_AV) và thời gian ĐẶT cho bước đó
        # (phút, SpTime) — 2 cột riêng, đơn vị phút sẵn trong CSDL nguồn (xác nhận người dùng
        # 2026-10-31 + 2026-11-01).
        "step_minutes": float(row.StTime_AV) if row.StTime_AV is not None else None,
        "step_minutes_setpoint": float(row.SpTime) if row.SpTime is not None else None,
        # Độ đục dịch lọc (EBC) thực/đặt — chỉ có ý nghĩa ở Nồi lọc (xác nhận người dùng 2026-11-01).
        "ebc_actual": float(row.EBC) if row.EBC is not None else None,
        "ebc_setpoint": float(row.SpEBC) if row.SpEBC is not None else None,
        # Khí thổi (AirFlow, lít/phút) — chỉ có ý nghĩa ở Nồi lắng xoáy, không có setpoint riêng
        # (xác nhận người dùng 2026-11-01).
        "air_flow": float(row.AirFlow) if row.AirFlow is not None else None,
        # Lưu lượng chuyển dịch thực/đặt (hl/h) — chỉ có ý nghĩa ở Chuyển dịch lạnh nhanh
        # (xác nhận người dùng 2026-11-01).
        "flow_actual": float(row.Flow) if row.Flow is not None else None,
        "flow_setpoint": float(row.SpFlow) if row.SpFlow is not None else None,
    }


def brewhouse_equipment_realtime_status(db: Session, equipment_id: int = RICE_COOKER_EQUIPMENT_ID,
                                        site: str = "dm") -> dict:
    """Trạng thái tức thời 1 thiết bị hệ nấu (lọc theo ID trong Brewhouse_Realtime)."""
    conn = _get_brewhouse_connection(db, site)
    step_labels = scada_mapping_svc.step_labels_by_equipment(db, site, DOMAIN).get(equipment_id, {})
    engine = create_engine(sqlconn_svc._build_url(conn), connect_args={"timeout": 4}, pool_pre_ping=False)
    try:
        with sqlconn_svc.safe_query(conn.name):
            metadata = MetaData()
            tbl = Table(BREWHOUSE_TABLE, metadata, autoload_with=engine)
            with engine.connect() as db_conn:
                row = db_conn.execute(
                    select(tbl.c.NewStep, tbl.c.BA_Year, tbl.c.BA_ONo, tbl.c.BA_BNo, tbl.c.EOPState,
                           tbl.c.S_0201TET, tbl.c.SPTemp, tbl.c.Volume, tbl.c.StTime_AV, tbl.c.SpTime,
                           tbl.c.EBC, tbl.c.SpEBC, tbl.c.AirFlow, tbl.c.Flow, tbl.c.SpFlow, tbl.c.BA_RecNo)
                    .where(tbl.c.ID == equipment_id)
                    .limit(1)
                ).first()
    finally:
        engine.dispose()

    if row is None:
        return {"available": False, "connection_name": conn.name}
    return {**_row_to_status(row, equipment_id, step_labels), "connection_name": conn.name}


def brewhouse_overview(db: Session, site: str = "dm") -> dict:
    """Trạng thái tức thời TOÀN BỘ thiết bị hệ nấu trong 1 lượt — 1 kết nối/1 câu query duy nhất
    (WHERE ID IN đúng danh sách thiết bị đã khai ở Tích hợp › Ánh xạ SCADA) thay vì gọi riêng
    từng thiết bị — tránh dội 13 round-trip WAN mỗi 1 giây cho trang Realtime (hiệu năng, mirror
    lý do filling_report() gộp 3 lần fetch thay vì fetch riêng từng mốc ca)."""
    conn = _get_brewhouse_connection(db, site)
    names = scada_mapping_svc.equipment_names(db, site, DOMAIN)
    step_labels = scada_mapping_svc.step_labels_by_equipment(db, site, DOMAIN)
    if not names:
        label = SITE_LABELS.get(site, site)
        raise DomainError(
            f"Chưa khai báo thiết bị hệ nấu nào cho nhà máy {label} — "
            "vào Tích hợp › Ánh xạ SCADA để khai báo."
        )
    engine = create_engine(sqlconn_svc._build_url(conn), connect_args={"timeout": 4}, pool_pre_ping=False)
    try:
        with sqlconn_svc.safe_query(conn.name):
            metadata = MetaData()
            tbl = Table(BREWHOUSE_TABLE, metadata, autoload_with=engine)
            with engine.connect() as db_conn:
                rows = db_conn.execute(
                    select(tbl.c.ID, tbl.c.NewStep, tbl.c.BA_Year, tbl.c.BA_ONo, tbl.c.BA_BNo,
                           tbl.c.EOPState, tbl.c.S_0201TET, tbl.c.SPTemp, tbl.c.Volume, tbl.c.StTime_AV,
                           tbl.c.SpTime, tbl.c.EBC, tbl.c.SpEBC, tbl.c.AirFlow, tbl.c.Flow, tbl.c.SpFlow,
                           tbl.c.BA_RecNo)
                    .where(tbl.c.ID.in_(names.keys()))
                ).all()
    finally:
        engine.dispose()

    equipment = {int(r.ID): _row_to_status(r, int(r.ID), step_labels.get(int(r.ID), {})) for r in rows}
    return {"available": bool(equipment), "equipment": equipment, "connection_name": conn.name}


def rice_cooker_realtime_status(db: Session) -> dict:
    """Nồi gạo (ID=1) — giữ tên hàm cũ, mirror chung qua equipment_id."""
    return brewhouse_equipment_realtime_status(db, RICE_COOKER_EQUIPMENT_ID)
