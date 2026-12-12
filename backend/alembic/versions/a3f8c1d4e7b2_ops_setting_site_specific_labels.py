"""ops_setting: nhan hien thi rieng theo nha may (ten day chuyen chiet + tram dien)

Revision ID: a3f8c1d4e7b2
Revises: d2d315cef590
Create Date: 2026-12-13

Viet tay (khong autogenerate). Yeu cau nguoi dung 2026-12-13: "O nha may thi ten day
chuyen se khac, ban co phuong an nao de toi sua ca ten ung voi nha may khac nhau khong" -
2 chuoi hien thi "Day chuyen 30.000 lon/gio" + "Tram 1250KVA + Tram 560KVA" o dashboard
Tong quan truoc day hardcode trong frontend/app.js (khong theo nha may nao ca). OpsSetting
da la bang 1-dong-duy-nhat-moi-database (tach biet hoan toan theo nha may - xem
site_registry.py) nen chi can them 2 cot NULLABLE o day, moi nha may tu dat ten rieng qua
man "Cai dat van hanh", khong phai sua code.

NULL = CHUA dat ten rieng (nha may moi, VD Ha Long luc moi tao) -> frontend hien placeholder
nhac dat ten, KHONG tu dong hien chu "Dong Mai". Rieng dong ops_setting DUY NHAT dang co that
(Dong Mai, tao boi migration 4b7c2e9a1f03 hoac tu get_settings() tu heal) duoc BACKFILL dung 2
chuoi cu de giao dien Dong Mai KHONG doi gi sau khi deploy migration nay.
"""
from alembic import op
import sqlalchemy as sa

revision = "a3f8c1d4e7b2"
down_revision = "d2d315cef590"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ops_setting", sa.Column("filling_line_label", sa.Unicode(length=255), nullable=True))
    op.add_column("ops_setting", sa.Column("energy_station_label", sa.Unicode(length=255), nullable=True))

    ops_setting = sa.table(
        "ops_setting",
        sa.column("filling_line_label", sa.Unicode(255)),
        sa.column("energy_station_label", sa.Unicode(255)),
    )
    op.get_bind().execute(
        ops_setting.update().values(
            filling_line_label="Dây chuyền 30.000 lon/giờ",
            energy_station_label="Trạm 1250KVA + Trạm 560KVA",
        )
    )


def downgrade() -> None:
    from app.alembic_mssql import prep_drop_columns
    prep_drop_columns(op.get_bind(), "ops_setting", ("filling_line_label", "energy_station_label"))
    op.drop_column("ops_setting", "filling_line_label")
    op.drop_column("ops_setting", "energy_station_label")
