"""Them cot pH vao Bang theo doi len men theo ngay

Revision ID: c7e5a1f90d4b
Revises: b4d6f1a2c9e3
Create Date: 2026-12-16

Yeu cau nguoi dung 2026-12-16: "Them cho toi cot pH vao day nua de ghi chep" (man Me san
xuat, tab Len men, bang theo doi hang ngay cua BatchTank). pH ghi cung luc voi nhiet do/do
Plato/mat do men/ap suat (cung 1 lan do dac), nen dung chung nhom "measured_by"/"measured_at"
voi cac truong do dac khac, khong can audit trail rieng (xem services/batch_tank_log.py
::upsert_daily_readings).
"""
from alembic import op
import sqlalchemy as sa

revision = "c7e5a1f90d4b"
down_revision = "b4d6f1a2c9e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("batch_tank_daily_reading", sa.Column("ph", sa.Float(), nullable=True))


def downgrade() -> None:
    from app.alembic_mssql import prep_drop_columns
    prep_drop_columns(op.get_bind(), "batch_tank_daily_reading", ("ph",))
    op.drop_column("batch_tank_daily_reading", "ph")
