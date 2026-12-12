"""txng_config_and_sync_log (khung tich hop Cong Truy xuat nguon goc Quoc gia)

Revision ID: 7d4e2a9c1b6f
Revises: 2f6a8b1c4d3e
Create Date: 2026-12-04

Viet tay (khong autogenerate) - xem models/integration.py (TxngConfig, TxngSyncLog) +
services/txng_client.py + services/txng_sync.py. Yeu cau nguoi dung 2026-12-04: "phac thao"
khung ket noi Cong TXNG Quoc gia (quantri.truyxuatnguongoc.gov.vn) - chi 2 bang moi, khong
dung cham gi toi schema nghiep vu hien co.
"""
from alembic import op
import sqlalchemy as sa

revision = "7d4e2a9c1b6f"
down_revision = "2f6a8b1c4d3e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "txng_config",
        sa.Column("config_id", sa.Unicode(length=32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("client_id", sa.Unicode(length=255), nullable=True),
        sa.Column("client_secret", sa.Unicode(length=255), nullable=True),
        sa.Column("sso_url", sa.Unicode(length=255), nullable=False),
        sa.Column("api_base_url", sa.Unicode(length=255), nullable=False),
        sa.Column("updated_by", sa.Unicode(length=255), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("config_id"),
    )
    op.create_table(
        "txng_sync_log",
        sa.Column("log_id", sa.Unicode(length=64), nullable=False),
        sa.Column("service", sa.Unicode(length=64), nullable=False),
        sa.Column("entity_type", sa.Unicode(length=64), nullable=False),
        sa.Column("entity_id", sa.Unicode(length=64), nullable=False),
        sa.Column("request_payload", sa.UnicodeText(), nullable=True),
        sa.Column("success", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("trace_code", sa.Unicode(length=128), nullable=True),
        sa.Column("response_body", sa.UnicodeText(), nullable=True),
        sa.Column("error", sa.UnicodeText(), nullable=True),
        sa.Column("created_by", sa.Unicode(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("log_id"),
    )
    op.create_index(op.f("ix_txng_sync_log_service"), "txng_sync_log", ["service"], unique=False)
    op.create_index(op.f("ix_txng_sync_log_entity_type"), "txng_sync_log", ["entity_type"], unique=False)
    op.create_index(op.f("ix_txng_sync_log_entity_id"), "txng_sync_log", ["entity_id"], unique=False)
    op.create_index(op.f("ix_txng_sync_log_created_at"), "txng_sync_log", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_txng_sync_log_created_at"), table_name="txng_sync_log")
    op.drop_index(op.f("ix_txng_sync_log_entity_id"), table_name="txng_sync_log")
    op.drop_index(op.f("ix_txng_sync_log_entity_type"), table_name="txng_sync_log")
    op.drop_index(op.f("ix_txng_sync_log_service"), table_name="txng_sync_log")
    op.drop_table("txng_sync_log")
    op.drop_table("txng_config")
