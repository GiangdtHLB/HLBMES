"""Dịch vụ đọc/ghi ánh xạ thiết bị + nhãn bước SCADA (xem models/scada_mapping.py) — dùng để
thay EQUIPMENT_NAMES/STEP_LABELS_BY_EQUIPMENT hardcode cũ trong services/brewhouse_external.py.

CACHE TRONG TIẾN TRÌNH — brewhouse_log.py poll SCADA mỗi 1 GIÂY (POLL_INTERVAL_SECONDS) và mỗi
lượt đều cần tra tên/nhãn bước thiết bị. Ánh xạ gần như không đổi (chỉ admin sửa thỉnh thoảng)
nên cache theo (site, domain) trong bộ nhớ tiến trình, chỉ làm mới khi có ghi qua đúng các hàm
upsert_*/delete_* bên dưới — tránh thêm 2 round-trip CSDL app mỗi giây lặp vô hạn."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..common import new_id, utcnow
from ..models.scada_mapping import ScadaEquipment, ScadaFieldMapping, ScadaStepLabel

_equipment_cache: dict[tuple[str, str], dict[int, str]] = {}
_step_label_cache: dict[tuple[str, str], dict[int, dict[int, str]]] = {}
_field_mapping_cache: dict[tuple[str, str], dict[str, ScadaFieldMapping]] = {}


def invalidate_cache(site: str | None = None, domain: str | None = None) -> None:
    if site is None and domain is None:
        _equipment_cache.clear()
        _step_label_cache.clear()
        _field_mapping_cache.clear()
        return
    for key in list(_equipment_cache) + list(_field_mapping_cache):
        if (site is None or key[0] == site) and (domain is None or key[1] == domain):
            _equipment_cache.pop(key, None)
            _step_label_cache.pop(key, None)
            _field_mapping_cache.pop(key, None)


def list_equipment(db: Session, site: str = "dm", domain: str = "brewhouse") -> list[ScadaEquipment]:
    return db.execute(
        select(ScadaEquipment)
        .where(ScadaEquipment.site == site, ScadaEquipment.domain == domain)
        .order_by(ScadaEquipment.sort_order, ScadaEquipment.equipment_id)
    ).scalars().all()


def list_step_labels(db: Session, site: str = "dm", domain: str = "brewhouse") -> list[ScadaStepLabel]:
    return db.execute(
        select(ScadaStepLabel)
        .where(ScadaStepLabel.site == site, ScadaStepLabel.domain == domain)
        .order_by(ScadaStepLabel.step_group, ScadaStepLabel.step_no)
    ).scalars().all()


def equipment_names(db: Session, site: str = "dm", domain: str = "brewhouse") -> dict[int, str]:
    """{equipment_id: tên hiển thị} — mirror EQUIPMENT_NAMES cũ, giờ đọc từ CSDL (cache)."""
    key = (site, domain)
    if key not in _equipment_cache:
        _equipment_cache[key] = {r.equipment_id: r.name for r in list_equipment(db, site, domain)}
    return _equipment_cache[key]


def step_labels_by_equipment(db: Session, site: str = "dm", domain: str = "brewhouse") -> dict[int, dict[int, str]]:
    """{equipment_id: {step_no: nhãn}} — mirror STEP_LABELS_BY_EQUIPMENT cũ: ghép ScadaEquipment.
    step_group với các ScadaStepLabel cùng step_group (nhiều equipment_id có thể trỏ CHUNG 1
    step_group, xem docstring models/scada_mapping.py)."""
    key = (site, domain)
    if key not in _step_label_cache:
        equipment = list_equipment(db, site, domain)
        labels_by_group: dict[str, dict[int, str]] = {}
        for lbl in list_step_labels(db, site, domain):
            labels_by_group.setdefault(lbl.step_group, {})[lbl.step_no] = lbl.label
        _step_label_cache[key] = {
            eq.equipment_id: labels_by_group.get(eq.step_group, {}) for eq in equipment
        }
    return _step_label_cache[key]


def upsert_equipment(db: Session, site: str, domain: str, equipment_id: int, name: str,
                     step_group: str, sort_order: int, user=None) -> ScadaEquipment:
    row = db.execute(
        select(ScadaEquipment).where(ScadaEquipment.site == site, ScadaEquipment.domain == domain,
                                     ScadaEquipment.equipment_id == equipment_id)
    ).scalar_one_or_none()
    if row is None:
        row = ScadaEquipment(id=new_id(), site=site, domain=domain, equipment_id=equipment_id)
        db.add(row)
    row.name = name
    row.step_group = step_group
    row.sort_order = sort_order
    row.updated_by = user.username if user else None
    row.updated_at = utcnow()
    db.commit()
    invalidate_cache(site, domain)
    return row


def delete_equipment(db: Session, site: str, domain: str, equipment_id: int) -> None:
    db.execute(delete(ScadaEquipment).where(
        ScadaEquipment.site == site, ScadaEquipment.domain == domain,
        ScadaEquipment.equipment_id == equipment_id,
    ))
    db.commit()
    invalidate_cache(site, domain)


def upsert_step_label(db: Session, site: str, domain: str, step_group: str, step_no: int,
                      label: str, user=None) -> ScadaStepLabel:
    row = db.execute(
        select(ScadaStepLabel).where(ScadaStepLabel.site == site, ScadaStepLabel.domain == domain,
                                     ScadaStepLabel.step_group == step_group, ScadaStepLabel.step_no == step_no)
    ).scalar_one_or_none()
    if row is None:
        row = ScadaStepLabel(id=new_id(), site=site, domain=domain, step_group=step_group, step_no=step_no)
        db.add(row)
    row.label = label
    row.updated_by = user.username if user else None
    row.updated_at = utcnow()
    db.commit()
    invalidate_cache(site, domain)
    return row


def delete_step_label(db: Session, site: str, domain: str, step_group: str, step_no: int) -> None:
    db.execute(delete(ScadaStepLabel).where(
        ScadaStepLabel.site == site, ScadaStepLabel.domain == domain,
        ScadaStepLabel.step_group == step_group, ScadaStepLabel.step_no == step_no,
    ))
    db.commit()
    invalidate_cache(site, domain)


def list_field_mappings(db: Session, site: str = "dm", domain: str = "filling_30k") -> list[ScadaFieldMapping]:
    return db.execute(
        select(ScadaFieldMapping)
        .where(ScadaFieldMapping.site == site, ScadaFieldMapping.domain == domain)
        .order_by(ScadaFieldMapping.field_key)
    ).scalars().all()


def field_mapping_by_key(db: Session, site: str = "dm", domain: str = "filling_30k") -> dict[str, ScadaFieldMapping]:
    """{field_key: ScadaFieldMapping} — mirror REALTIME_TABLE + tên cột hardcode cũ trong
    services/filling_external.py, giờ đọc từ CSDL (cache, xem docstring module)."""
    key = (site, domain)
    if key not in _field_mapping_cache:
        _field_mapping_cache[key] = {r.field_key: r for r in list_field_mappings(db, site, domain)}
    return _field_mapping_cache[key]


def upsert_field_mapping(db: Session, site: str, domain: str, field_key: str, label: str,
                         source_table: str, source_column: str, user=None) -> ScadaFieldMapping:
    row = db.execute(
        select(ScadaFieldMapping).where(ScadaFieldMapping.site == site, ScadaFieldMapping.domain == domain,
                                        ScadaFieldMapping.field_key == field_key)
    ).scalar_one_or_none()
    if row is None:
        row = ScadaFieldMapping(id=new_id(), site=site, domain=domain, field_key=field_key)
        db.add(row)
    row.label = label
    row.source_table = source_table
    row.source_column = source_column
    row.updated_by = user.username if user else None
    row.updated_at = utcnow()
    db.commit()
    invalidate_cache(site, domain)
    return row


def delete_field_mapping(db: Session, site: str, domain: str, field_key: str) -> None:
    db.execute(delete(ScadaFieldMapping).where(
        ScadaFieldMapping.site == site, ScadaFieldMapping.domain == domain,
        ScadaFieldMapping.field_key == field_key,
    ))
    db.commit()
    invalidate_cache(site, domain)
