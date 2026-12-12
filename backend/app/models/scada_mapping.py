"""Ánh xạ thiết bị + nhãn bước quy trình SCADA cho các màn hình Realtime nghiệp vụ (hệ nấu bia
— nhiều thiết bị, cần ScadaEquipment/ScadaStepLabel bên dưới) — admin khai báo qua Tích hợp ›
Ánh xạ SCADA, thay cho EQUIPMENT_NAMES/STEP_LABELS_BY_EQUIPMENT hardcode cũ trong services/
brewhouse_external.py. Yêu cầu người dùng 2026-12-05: "khai báo ánh xạ tại tab đó của nhà máy
đông mai" — mỗi nhà máy (`site`) khai riêng, để sau này thêm nhà máy khác không phải sửa code.
Migration hạt giống chép đúng giá trị Đông Mai ("dm") đang hardcode, không đổi hành vi.

ScadaStepLabel tách riêng khỏi ScadaEquipment theo `step_group` (không phải theo equipment_id)
vì nhiều thiết bị dùng CHUNG 1 bộ nhãn bước (dây nấu 2 dùng lại đúng số thứ tự bước của dây nấu
1, chỉ đổi tiền tố tên hiển thị — xem _relabel() cũ) — nếu khai theo site+domain+step_group+
step_no thì mỗi dây chỉ cần đúng 1 bộ nhãn, không lặp dữ liệu cho mỗi thiết bị tương ứng.

ScadaFieldMapping: cho màn hình chỉ có ĐÚNG 1 "thiết bị" nên không cần ID/step_group (vd máy
chiết 30K) — ở đây mỗi trường chuẩn MES (`field_key`, vd "machine_running") ánh xạ thẳng tới 1
cột (`source_column`) trong 1 bảng (`source_table`) của CSDL SCADA ngoài, thay cho tên bảng/cột
hardcode cũ trong services/filling_external.py. Yêu cầu người dùng 2026-12-05 (sau khi xem demo
"Ánh xạ dữ liệu Braumat" dạng Trường chuẩn MES → Bảng nguồn → Cột nguồn): áp dụng đúng kiểu ánh
xạ này cho máy chiết 30K Realtime. Kiểu dữ liệu Python của từng field_key (bool/int/float/
datetime) vẫn cố định trong code (FIELD_TYPES ở services/filling_external.py) — chỉ TÊN bảng/cột
nguồn là admin sửa được, vì ý nghĩa nghiệp vụ của "Trạng thái máy" luôn là bool bất kể cột nguồn
tên gì."""

from datetime import datetime
from typing import Optional

from sqlalchemy import Integer, Unicode, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..common import UTCDateTime, new_id, utcnow
from ..database import Base


class ScadaEquipment(Base):
    """1 thiết bị vật lý (cột ID trong bảng SCADA, vd Brewhouse_Realtime.ID) của 1 `domain`
    (hiện chỉ "brewhouse") tại 1 `site` (nhà máy) -> tên hiển thị + `step_group` (bộ nhãn bước
    dùng chung với các thiết bị khác cùng step_group, xem ScadaStepLabel)."""
    __tablename__ = "scada_equipment"
    __table_args__ = (
        UniqueConstraint("site", "domain", "equipment_id", name="uq_scada_equipment_site_domain_id"),
    )

    id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    site: Mapped[str] = mapped_column(Unicode(16), default="dm")
    domain: Mapped[str] = mapped_column(Unicode(32))
    equipment_id: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(Unicode(255))
    step_group: Mapped[str] = mapped_column(Unicode(16))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    updated_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class ScadaStepLabel(Base):
    """Nhãn 1 bước quy trình (cột NewStep trong bảng SCADA) theo `step_group` — nhiều
    ScadaEquipment có thể trỏ cùng 1 step_group (xem docstring module)."""
    __tablename__ = "scada_step_label"
    __table_args__ = (
        UniqueConstraint("site", "domain", "step_group", "step_no", name="uq_scada_step_label"),
    )

    id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    site: Mapped[str] = mapped_column(Unicode(16), default="dm")
    domain: Mapped[str] = mapped_column(Unicode(32))
    step_group: Mapped[str] = mapped_column(Unicode(16))
    step_no: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(Unicode(64))
    updated_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class ScadaFieldMapping(Base):
    """1 trường chuẩn MES (`field_key`, vd "machine_running") của 1 `domain` (vd "filling_30k")
    tại 1 `site` -> bảng/cột nguồn thật trong CSDL SCADA ngoài. Khác ScadaEquipment/ScadaStepLabel
    ở chỗ không có khái niệm nhiều thiết bị/ID — domain này chỉ có 1 dòng snapshot duy nhất."""
    __tablename__ = "scada_field_mapping"
    __table_args__ = (
        UniqueConstraint("site", "domain", "field_key", name="uq_scada_field_mapping"),
    )

    id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    site: Mapped[str] = mapped_column(Unicode(16), default="dm")
    domain: Mapped[str] = mapped_column(Unicode(32))
    field_key: Mapped[str] = mapped_column(Unicode(64))
    label: Mapped[str] = mapped_column(Unicode(255))
    source_table: Mapped[str] = mapped_column(Unicode(128))
    source_column: Mapped[str] = mapped_column(Unicode(128))
    updated_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
