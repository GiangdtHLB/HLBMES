"""da nha may: app_user.allowed_sites + user_session.site_id

Revision ID: d2d315cef590
Revises: 9a1c3e7f2b5d
Create Date: 2026-12-12

Viet tay (khong autogenerate). Xac nhan nguoi dung 2026-12-12: moi nha may 1 database tach
biet hoan toan (Cach B - khong dong bo song), tai khoan dung chung, chon/doi nha may ngay
trong phien khong can dang xuat lai - xem app/site_registry.py, app/database.py::get_db,
app/routers/auth.py::list_sites/select_site.

- app_user.allowed_sites (Unicode(255), default "*"): csv ma nha may (site_registry.py) hoac
  "*" - nha may nao tai khoan nay duoc chon de lam viec. Khac scope_* (gioi han DU LIEU trong
  1 database) - day la chon DUNG DATABASE nao.
- user_session.site_id (Unicode(32), nullable): nha may dang chon cho phien dang nhap hien
  tai (NULL = chua chon).
"""
from alembic import op
import sqlalchemy as sa

revision = "d2d315cef590"
down_revision = "9a1c3e7f2b5d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("app_user", sa.Column("allowed_sites", sa.Unicode(length=255),
                                        nullable=False, server_default="*"))
    op.add_column("user_session", sa.Column("site_id", sa.Unicode(length=32), nullable=True))


def downgrade() -> None:
    from app.alembic_mssql import prep_drop_columns
    op.drop_column("user_session", "site_id")
    prep_drop_columns(op.get_bind(), "app_user", ("allowed_sites",))
    op.drop_column("app_user", "allowed_sites")
