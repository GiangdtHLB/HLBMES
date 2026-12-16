"""Dieu chuyen lien nha may: chieu NHAN that (CSDL-to-CSDL) + lien ket FactoryLocation->site

Revision ID: b4d6f1a2c9e3
Revises: a3f8c1d4e7b2
Create Date: 2026-12-13

Yeu cau nguoi dung 2026-12-13: "Dieu chuyen giua 2 nha may o kho NVL cong ty... van phai
dien lai chi tieu theo Ha Long... phai duoc KCS ky, thu kho ky xac nhan thi vat tu do moi
ve kho". Rà code xac nhan "Dieu chuyen Cong ty -> Nha may khac" hien tai CHI MOT CHIEU:
chi tru ton ben nguon, FactoryLocation chi la danh muc ten tinh, KHONG tao gi ben dich.

2 thay doi:
1. factory_location.site_code (nullable) - lien ket (tuy chon) toi ma site_registry (vd
   "hl") khi nha may dich cung chay chinh he MES nay. De trong = nha may ngoai he thong,
   giu nguyen hanh vi cu (chi xuat kho co gan nhan).
2. Bang moi incoming_factory_transfer (o CSDL DICH): dong "cho nhan" tao tu dong khi nguon
   bam "Dieu chuyen" (ghi truc tiep qua site_registry, mirror sync_materials_to_sites) - Thu
   kho dich "Nhan kho" moi that su goi receive() (tu vao HOLD neu vat tu can KCS duyet, dung
   luong co san, khong lam moi).
"""
from alembic import op
import sqlalchemy as sa

revision = "b4d6f1a2c9e3"
down_revision = "a3f8c1d4e7b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("factory_location", sa.Column("site_code", sa.Unicode(length=64), nullable=True))

    op.create_table(
        "incoming_factory_transfer",
        sa.Column("transfer_id", sa.Unicode(length=64), nullable=False),
        sa.Column("source_site_code", sa.Unicode(length=64), nullable=False),
        sa.Column("source_site_label", sa.Unicode(length=255), nullable=False),
        sa.Column("source_movement_id", sa.Unicode(length=64), nullable=False),
        sa.Column("source_lot_code", sa.Unicode(length=64), nullable=False),
        sa.Column("source_lot_year", sa.Integer(), nullable=False),
        sa.Column("material_code", sa.Unicode(length=64), nullable=False),
        sa.Column("material_id", sa.Unicode(length=64), sa.ForeignKey("material.material_id"), nullable=True),
        sa.Column("quantity", sa.Float(), nullable=False),
        sa.Column("uom", sa.Unicode(length=255), nullable=False),
        sa.Column("reason", sa.UnicodeText(), nullable=True),
        sa.Column("transferred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Unicode(length=32), nullable=False, server_default="pending"),
        sa.Column("received_lot_id", sa.Unicode(length=64), sa.ForeignKey("material_lot.lot_id"), nullable=True),
        sa.Column("received_by", sa.Unicode(length=255), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reject_reason", sa.UnicodeText(), nullable=True),
        sa.Column("decided_by", sa.Unicode(length=255), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("transfer_id"),
        sa.UniqueConstraint("source_site_code", "source_movement_id", name="uq_incoming_transfer_source"),
    )
    op.create_index("ix_incoming_factory_transfer_source_site_code", "incoming_factory_transfer", ["source_site_code"])
    op.create_index("ix_incoming_factory_transfer_source_movement_id", "incoming_factory_transfer", ["source_movement_id"])
    op.create_index("ix_incoming_factory_transfer_material_code", "incoming_factory_transfer", ["material_code"])
    op.create_index("ix_incoming_factory_transfer_status", "incoming_factory_transfer", ["status"])


def downgrade() -> None:
    from app.alembic_mssql import prep_drop_columns
    op.drop_index("ix_incoming_factory_transfer_status", table_name="incoming_factory_transfer")
    op.drop_index("ix_incoming_factory_transfer_material_code", table_name="incoming_factory_transfer")
    op.drop_index("ix_incoming_factory_transfer_source_movement_id", table_name="incoming_factory_transfer")
    op.drop_index("ix_incoming_factory_transfer_source_site_code", table_name="incoming_factory_transfer")
    op.drop_table("incoming_factory_transfer")
    prep_drop_columns(op.get_bind(), "factory_location", ("site_code",))
    op.drop_column("factory_location", "site_code")
