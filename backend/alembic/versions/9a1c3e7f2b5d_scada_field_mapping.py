"""scada_field_mapping (anh xa truong chuan MES -> bang/cot nguon, may chiet 30K)

Revision ID: 9a1c3e7f2b5d
Revises: 4b7c2e9a1f03
Create Date: 2026-12-05

Viet tay (khong autogenerate) - xem models/scada_mapping.py (ScadaFieldMapping) +
services/scada_mapping.py. Yeu cau nguoi dung 2026-12-05 (sau khi xem demo "Anh xa du lieu
Braumat" dang Truong chuan MES -> Bang nguon -> Cot nguon): ap dung dung kieu anh xa nay cho
may chiet 30K Realtime - thay REALTIME_TABLE + ten cot hardcode cu trong
services/filling_external.py bang bang CSDL admin sua duoc, hat giong CHEP DUNG gia tri dang
hardcode cho site "dm" (Dong Mai, domain "filling_30k") - KHONG doi hanh vi hien tai.
"""
import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

revision = "9a1c3e7f2b5d"
down_revision = "4b7c2e9a1f03"
branch_labels = None
depends_on = None

SITE = "dm"
DOMAIN = "filling_30k"
TABLE = "30K_Realtime"

# field_key -> nhan + cot nguon - dump tu filling_realtime_status() (filling_external.py truoc
# khi refactor). "Clean_Fulshing" la ten cot THAT trong CSDL SCADA ngoai (loi chinh ta von co
# san ben nguon, khong phai loi MES) - chep dung, khong "sua".
FIELD_SEED = [
    {"field_key": "machine_running", "label": "Trạng thái máy", "source_column": "MachineRunning"},
    {"field_key": "production_flow", "label": "Lưu lượng hiện tại", "source_column": "Production_Flow"},
    {"field_key": "machine_speed", "label": "Tốc độ máy", "source_column": "MachineSpeed"},
    {"field_key": "total_product", "label": "Sản lượng lũy kế", "source_column": "TotalProduct"},
    {"field_key": "total_can", "label": "Số lon lũy kế", "source_column": "TotalCan"},
    {"field_key": "clean_flushing", "label": "Tráng nước nóng", "source_column": "Clean_Fulshing"},
    {"field_key": "rins_return_gas_channel", "label": "Đuổi CO2", "source_column": "RinsReturnGasChannel"},
    {"field_key": "last_update", "label": "Thời gian cập nhật", "source_column": "LastUpdate"},
]


def upgrade() -> None:
    op.create_table(
        "scada_field_mapping",
        sa.Column("id", sa.Unicode(length=64), nullable=False),
        sa.Column("site", sa.Unicode(length=16), nullable=False),
        sa.Column("domain", sa.Unicode(length=32), nullable=False),
        sa.Column("field_key", sa.Unicode(length=64), nullable=False),
        sa.Column("label", sa.Unicode(length=255), nullable=False),
        sa.Column("source_table", sa.Unicode(length=128), nullable=False),
        sa.Column("source_column", sa.Unicode(length=128), nullable=False),
        sa.Column("updated_by", sa.Unicode(length=255), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("site", "domain", "field_key", name="uq_scada_field_mapping"),
    )

    now = datetime.now(timezone.utc)

    field_tbl = sa.table(
        "scada_field_mapping",
        sa.column("id"), sa.column("site"), sa.column("domain"), sa.column("field_key"),
        sa.column("label"), sa.column("source_table"), sa.column("source_column"),
        sa.column("updated_by"), sa.column("updated_at"),
    )

    op.bulk_insert(field_tbl, [
        {"id": str(uuid.uuid4()), "site": SITE, "domain": DOMAIN, "source_table": TABLE,
         "updated_by": None, "updated_at": now, **row}
        for row in FIELD_SEED
    ])


def downgrade() -> None:
    op.drop_table("scada_field_mapping")
