"""scada_mapping (anh xa thiet bi + nhan buoc he nau, nha may Dong Mai)

Revision ID: 4b7c2e9a1f03
Revises: 7d4e2a9c1b6f
Create Date: 2026-12-05

Viet tay (khong autogenerate) - xem models/scada_mapping.py (ScadaEquipment, ScadaStepLabel) +
services/scada_mapping.py. Yeu cau nguoi dung 2026-12-05: "khai bao anh xa tai tab do cua nha
may dong mai" - thay EQUIPMENT_NAMES/STEP_LABELS_BY_EQUIPMENT hardcode cu trong
services/brewhouse_external.py bang bang CSDL admin sua duoc, hat giong CHEP DUNG gia tri dang
hardcode cho site "dm" (Dong Mai, domain "brewhouse") - KHONG doi hanh vi hien tai. Du lieu hat
giong lay bang cach dump truc tiep EQUIPMENT_NAMES/STEP_LABELS_BY_EQUIPMENT (qua _relabel()) cua
brewhouse_external.py truoc khi refactor, khong go tay - xem chu thich tung dong duoi day.
"""
import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

revision = "4b7c2e9a1f03"
down_revision = "7d4e2a9c1b6f"
branch_labels = None
depends_on = None

SITE = "dm"
DOMAIN = "brewhouse"

# equipment_id -> ten hien thi + step_group (bo nhan buoc dung chung) - dump tu EQUIPMENT_NAMES
# (brewhouse_external.py truoc khi refactor). step_group: "cl1"/"cl2" (Chuyen dich lanh nhanh)
# khong co dong nao trong STEP_LABEL_SEED (thiet bi nay von khong co nhan buoc rieng, luon hien
# "Buoc N" - dung hanh vi cu).
EQUIPMENT_SEED = [
    {"equipment_id": 1, "name": "Nồi gạo", "step_group": "rc1", "sort_order": 1},
    {"equipment_id": 2, "name": "Nồi malt 1", "step_group": "mt1", "sort_order": 2},
    {"equipment_id": 3, "name": "Nồi lọc 1", "step_group": "lt1", "sort_order": 3},
    {"equipment_id": 4, "name": "Nồi trung gian 1", "step_group": "hv1", "sort_order": 4},
    {"equipment_id": 5, "name": "Nồi sôi hoa 1", "step_group": "wk1", "sort_order": 5},
    {"equipment_id": 6, "name": "Nồi lắng xoáy 1", "step_group": "whp1", "sort_order": 6},
    {"equipment_id": 7, "name": "Chuyển dịch lạnh nhanh 1", "step_group": "cl1", "sort_order": 7},
    {"equipment_id": 8, "name": "Nồi malt 2", "step_group": "mt2", "sort_order": 8},
    {"equipment_id": 9, "name": "Nồi lọc 2", "step_group": "lt2", "sort_order": 9},
    {"equipment_id": 10, "name": "Nồi trung gian 2", "step_group": "hv2", "sort_order": 10},
    {"equipment_id": 11, "name": "Nồi sôi hoa 2", "step_group": "wk2", "sort_order": 11},
    {"equipment_id": 12, "name": "Nồi lắng xoáy 2", "step_group": "whp2", "sort_order": 12},
    {"equipment_id": 13, "name": "Chuyển dịch lạnh nhanh 2", "step_group": "cl2", "sort_order": 13},
]

# step_group/step_no -> nhan - dump tu STEP_LABELS_BY_EQUIPMENT (bao gom ca cac thiet bi day 2
# da qua _relabel() cu, vd "hv2"/step_no=3 giu nguyen "HV2 Tranfer>WK1" - _relabel chi doi tien
# to DAU CAU (count=1), khong doi het moi cho xuat hien - day la hanh vi THAT cua code cu, chep
# dung khong "sua" lai).
STEP_LABEL_SEED = [
    {"step_group": "rc1", "step_no": 2, "label": "RC1 Mash in Rice"},
    {"step_group": "rc1", "step_no": 3, "label": "RC1 Pulse"},
    {"step_group": "rc1", "step_no": 4, "label": "RC1 Sel MashTun"},
    {"step_group": "rc1", "step_no": 5, "label": "RC1 Heat Up"},
    {"step_group": "rc1", "step_no": 6, "label": "RC1 Rest"},
    {"step_group": "rc1", "step_no": 7, "label": "RC1 Synch 02"},
    {"step_group": "rc1", "step_no": 9, "label": "RC1 Tranfer 01"},
    {"step_group": "rc1", "step_no": 10, "label": "RC1 Pulse->MT"},
    {"step_group": "rc1", "step_no": 11, "label": "RC1 Synch 03"},
    {"step_group": "rc1", "step_no": 13, "label": "RC1 End"},
    {"step_group": "mt1", "step_no": 1, "label": "MT1 Wait"},
    {"step_group": "mt1", "step_no": 2, "label": "MT1 Start Check"},
    {"step_group": "mt1", "step_no": 3, "label": "MT1 Wait"},
    {"step_group": "mt1", "step_no": 4, "label": "MT1 Mash In Malt"},
    {"step_group": "mt1", "step_no": 5, "label": "MT1 Heat Up"},
    {"step_group": "mt1", "step_no": 6, "label": "MT1 Rest"},
    {"step_group": "mt1", "step_no": 7, "label": "MT1 Synch 02"},
    {"step_group": "mt1", "step_no": 9, "label": "MT1 Receive<RC"},
    {"step_group": "mt1", "step_no": 10, "label": "MT1 Synch 03"},
    {"step_group": "mt1", "step_no": 12, "label": "MT1 Rest"},
    {"step_group": "mt1", "step_no": 13, "label": "MT1 Heat Up"},
    {"step_group": "mt1", "step_no": 14, "label": "MT1 Rest"},
    {"step_group": "mt1", "step_no": 15, "label": "MT1 Sel LT"},
    {"step_group": "mt1", "step_no": 16, "label": "MT1 Synch 04"},
    {"step_group": "mt1", "step_no": 18, "label": "MT1 Heat Up"},
    {"step_group": "mt1", "step_no": 19, "label": "MT1 Synch 05"},
    {"step_group": "mt1", "step_no": 21, "label": "MT1 Tranfer>LT"},
    {"step_group": "mt1", "step_no": 22, "label": "MT1 Pulse>LT"},
    {"step_group": "mt1", "step_no": 23, "label": "MT1 Synch 06"},
    {"step_group": "mt1", "step_no": 25, "label": "MT1 End"},
    {"step_group": "lt1", "step_no": 1, "label": "LT1 Wait"},
    {"step_group": "lt1", "step_no": 2, "label": "LT1 Synch 01"},
    {"step_group": "lt1", "step_no": 4, "label": "LT1 Start Check"},
    {"step_group": "lt1", "step_no": 5, "label": "LT1 Under Water"},
    {"step_group": "lt1", "step_no": 6, "label": "LT1 Synch 02"},
    {"step_group": "lt1", "step_no": 8, "label": "LT1 Receive<MT"},
    {"step_group": "lt1", "step_no": 9, "label": "LT1 Synch 03"},
    {"step_group": "lt1", "step_no": 11, "label": "LT1 Draw Off"},
    {"step_group": "lt1", "step_no": 12, "label": "LT1 Circulate"},
    {"step_group": "lt1", "step_no": 14, "label": "LT1 First Wort"},
    {"step_group": "lt1", "step_no": 15, "label": "LT1 Deepcut_Water"},
    {"step_group": "lt1", "step_no": 16, "label": "LT1 Recirc"},
    {"step_group": "lt1", "step_no": 17, "label": "LT1 SecondWort"},
    {"step_group": "lt1", "step_no": 18, "label": "LT1 Position"},
    {"step_group": "lt1", "step_no": 20, "label": "LT1 Grain Out"},
    {"step_group": "lt1", "step_no": 21, "label": "LT1 Pre.Position"},
    {"step_group": "lt1", "step_no": 22, "label": "LT1 Close Grains"},
    {"step_group": "lt1", "step_no": 23, "label": "LT1 Rinse Top"},
    {"step_group": "lt1", "step_no": 24, "label": "LT1 Rinse Bottom"},
    {"step_group": "lt1", "step_no": 25, "label": "LT1 Pulse>Drain"},
    {"step_group": "lt1", "step_no": 26, "label": "LT1 Empty"},
    {"step_group": "lt1", "step_no": 27, "label": "LT1 End"},
    {"step_group": "hv1", "step_no": 2, "label": "HV1 Start Position"},
    {"step_group": "hv1", "step_no": 3, "label": "HV1 Tranfer>WK1"},
    {"step_group": "hv1", "step_no": 4, "label": "HV1 Pulse>Drain"},
    {"step_group": "hv1", "step_no": 6, "label": "HV1 End"},
    {"step_group": "wk1", "step_no": 1, "label": "WK1 Wait PreRun"},
    {"step_group": "wk1", "step_no": 2, "label": "WK1 Fill Heat"},
    {"step_group": "wk1", "step_no": 4, "label": "WK1 Heat Up"},
    {"step_group": "wk1", "step_no": 5, "label": "WK1 Heat to boil"},
    {"step_group": "wk1", "step_no": 6, "label": "WK1 Sample"},
    {"step_group": "wk1", "step_no": 8, "label": "WK1 Boiling 1"},
    {"step_group": "wk1", "step_no": 9, "label": "WK1 Boiling 2"},
    {"step_group": "wk1", "step_no": 11, "label": "WK1 Boiling 2"},
    {"step_group": "wk1", "step_no": 13, "label": "WK1 Boiling 3"},
    {"step_group": "wk1", "step_no": 14, "label": "WK1 Boiling With..."},
    {"step_group": "wk1", "step_no": 15, "label": "WK1 CheckDensity"},
    {"step_group": "wk1", "step_no": 17, "label": "WK1 ReboilAdd"},
    {"step_group": "wk1", "step_no": 19, "label": "WK1 Transfer->W..."},
    {"step_group": "wk1", "step_no": 20, "label": "WK1 Pulse->WhP"},
    {"step_group": "wk1", "step_no": 22, "label": "WK1 Drain"},
    {"step_group": "wk1", "step_no": 23, "label": "WK1 End"},
    {"step_group": "whp1", "step_no": 2, "label": "WHP1 Start"},
    {"step_group": "whp1", "step_no": 4, "label": "WHP1 Receive WK"},
    {"step_group": "whp1", "step_no": 6, "label": "WHP1 Rest"},
    {"step_group": "whp1", "step_no": 7, "label": "WHP1 HW Drain"},
    {"step_group": "whp1", "step_no": 8, "label": "WHP1 PreRun"},
    {"step_group": "whp1", "step_no": 9, "label": "WHP1->WC1"},
    {"step_group": "whp1", "step_no": 10, "label": "WHP1->WC2"},
    {"step_group": "whp1", "step_no": 11, "label": "WHP1 PushWort"},
    {"step_group": "whp1", "step_no": 12, "label": "WHP1 Pulse Wait"},
    {"step_group": "whp1", "step_no": 13, "label": "WHP1 Circulation"},
    {"step_group": "whp1", "step_no": 14, "label": "WHP1->GrainSpent"},
    {"step_group": "whp1", "step_no": 15, "label": "WHP1 Pulse"},
    {"step_group": "whp1", "step_no": 16, "label": "WHP1 Pulse"},
    {"step_group": "whp1", "step_no": 17, "label": "WHP1 Pulse"},
    {"step_group": "whp1", "step_no": 18, "label": "WHP1 Empty"},
    {"step_group": "whp1", "step_no": 19, "label": "WHP1 End"},
    {"step_group": "mt2", "step_no": 1, "label": "MT2 Wait"},
    {"step_group": "mt2", "step_no": 2, "label": "MT2 Start Check"},
    {"step_group": "mt2", "step_no": 3, "label": "MT2 Wait"},
    {"step_group": "mt2", "step_no": 4, "label": "MT2 Mash In Malt"},
    {"step_group": "mt2", "step_no": 5, "label": "MT2 Heat Up"},
    {"step_group": "mt2", "step_no": 6, "label": "MT2 Rest"},
    {"step_group": "mt2", "step_no": 7, "label": "MT2 Synch 02"},
    {"step_group": "mt2", "step_no": 9, "label": "MT2 Receive<RC"},
    {"step_group": "mt2", "step_no": 10, "label": "MT2 Synch 03"},
    {"step_group": "mt2", "step_no": 12, "label": "MT2 Rest"},
    {"step_group": "mt2", "step_no": 13, "label": "MT2 Heat Up"},
    {"step_group": "mt2", "step_no": 14, "label": "MT2 Rest"},
    {"step_group": "mt2", "step_no": 15, "label": "MT2 Sel LT"},
    {"step_group": "mt2", "step_no": 16, "label": "MT2 Synch 04"},
    {"step_group": "mt2", "step_no": 18, "label": "MT2 Heat Up"},
    {"step_group": "mt2", "step_no": 19, "label": "MT2 Synch 05"},
    {"step_group": "mt2", "step_no": 21, "label": "MT2 Tranfer>LT"},
    {"step_group": "mt2", "step_no": 22, "label": "MT2 Pulse>LT"},
    {"step_group": "mt2", "step_no": 23, "label": "MT2 Synch 06"},
    {"step_group": "mt2", "step_no": 25, "label": "MT2 End"},
    {"step_group": "lt2", "step_no": 1, "label": "LT2 Wait"},
    {"step_group": "lt2", "step_no": 2, "label": "LT2 Synch 01"},
    {"step_group": "lt2", "step_no": 4, "label": "LT2 Start Check"},
    {"step_group": "lt2", "step_no": 5, "label": "LT2 Under Water"},
    {"step_group": "lt2", "step_no": 6, "label": "LT2 Synch 02"},
    {"step_group": "lt2", "step_no": 8, "label": "LT2 Receive<MT"},
    {"step_group": "lt2", "step_no": 9, "label": "LT2 Synch 03"},
    {"step_group": "lt2", "step_no": 11, "label": "LT2 Draw Off"},
    {"step_group": "lt2", "step_no": 12, "label": "LT2 Circulate"},
    {"step_group": "lt2", "step_no": 14, "label": "LT2 First Wort"},
    {"step_group": "lt2", "step_no": 15, "label": "LT2 Deepcut_Water"},
    {"step_group": "lt2", "step_no": 16, "label": "LT2 Recirc"},
    {"step_group": "lt2", "step_no": 17, "label": "LT2 SecondWort"},
    {"step_group": "lt2", "step_no": 18, "label": "LT2 Position"},
    {"step_group": "lt2", "step_no": 20, "label": "LT2 Grain Out"},
    {"step_group": "lt2", "step_no": 21, "label": "LT2 Pre.Position"},
    {"step_group": "lt2", "step_no": 22, "label": "LT2 Close Grains"},
    {"step_group": "lt2", "step_no": 23, "label": "LT2 Rinse Top"},
    {"step_group": "lt2", "step_no": 24, "label": "LT2 Rinse Bottom"},
    {"step_group": "lt2", "step_no": 25, "label": "LT2 Pulse>Drain"},
    {"step_group": "lt2", "step_no": 26, "label": "LT2 Empty"},
    {"step_group": "lt2", "step_no": 27, "label": "LT2 End"},
    {"step_group": "hv2", "step_no": 2, "label": "HV2 Start Position"},
    {"step_group": "hv2", "step_no": 3, "label": "HV2 Tranfer>WK1"},
    {"step_group": "hv2", "step_no": 4, "label": "HV2 Pulse>Drain"},
    {"step_group": "hv2", "step_no": 6, "label": "HV2 End"},
    {"step_group": "wk2", "step_no": 1, "label": "WK2 Wait PreRun"},
    {"step_group": "wk2", "step_no": 2, "label": "WK2 Fill Heat"},
    {"step_group": "wk2", "step_no": 4, "label": "WK2 Heat Up"},
    {"step_group": "wk2", "step_no": 5, "label": "WK2 Heat to boil"},
    {"step_group": "wk2", "step_no": 6, "label": "WK2 Sample"},
    {"step_group": "wk2", "step_no": 8, "label": "WK2 Boiling 1"},
    {"step_group": "wk2", "step_no": 9, "label": "WK2 Boiling 2"},
    {"step_group": "wk2", "step_no": 11, "label": "WK2 Boiling 2"},
    {"step_group": "wk2", "step_no": 13, "label": "WK2 Boiling 3"},
    {"step_group": "wk2", "step_no": 14, "label": "WK2 Boiling With..."},
    {"step_group": "wk2", "step_no": 15, "label": "WK2 CheckDensity"},
    {"step_group": "wk2", "step_no": 17, "label": "WK2 ReboilAdd"},
    {"step_group": "wk2", "step_no": 19, "label": "WK2 Transfer->W..."},
    {"step_group": "wk2", "step_no": 20, "label": "WK2 Pulse->WhP"},
    {"step_group": "wk2", "step_no": 22, "label": "WK2 Drain"},
    {"step_group": "wk2", "step_no": 23, "label": "WK2 End"},
    {"step_group": "whp2", "step_no": 2, "label": "WHP2 Start"},
    {"step_group": "whp2", "step_no": 4, "label": "WHP2 Receive WK"},
    {"step_group": "whp2", "step_no": 6, "label": "WHP2 Rest"},
    {"step_group": "whp2", "step_no": 7, "label": "WHP2 HW Drain"},
    {"step_group": "whp2", "step_no": 8, "label": "WHP2 PreRun"},
    {"step_group": "whp2", "step_no": 9, "label": "WHP2->WC1"},
    {"step_group": "whp2", "step_no": 10, "label": "WHP2->WC2"},
    {"step_group": "whp2", "step_no": 11, "label": "WHP2 PushWort"},
    {"step_group": "whp2", "step_no": 12, "label": "WHP2 Pulse Wait"},
    {"step_group": "whp2", "step_no": 13, "label": "WHP2 Circulation"},
    {"step_group": "whp2", "step_no": 14, "label": "WHP2->GrainSpent"},
    {"step_group": "whp2", "step_no": 15, "label": "WHP2 Pulse"},
    {"step_group": "whp2", "step_no": 16, "label": "WHP2 Pulse"},
    {"step_group": "whp2", "step_no": 17, "label": "WHP2 Pulse"},
    {"step_group": "whp2", "step_no": 18, "label": "WHP2 Empty"},
    {"step_group": "whp2", "step_no": 19, "label": "WHP2 End"},
]


def upgrade() -> None:
    op.create_table(
        "scada_equipment",
        sa.Column("id", sa.Unicode(length=64), nullable=False),
        sa.Column("site", sa.Unicode(length=16), nullable=False),
        sa.Column("domain", sa.Unicode(length=32), nullable=False),
        sa.Column("equipment_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Unicode(length=255), nullable=False),
        sa.Column("step_group", sa.Unicode(length=16), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_by", sa.Unicode(length=255), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("site", "domain", "equipment_id", name="uq_scada_equipment_site_domain_id"),
    )
    op.create_table(
        "scada_step_label",
        sa.Column("id", sa.Unicode(length=64), nullable=False),
        sa.Column("site", sa.Unicode(length=16), nullable=False),
        sa.Column("domain", sa.Unicode(length=32), nullable=False),
        sa.Column("step_group", sa.Unicode(length=16), nullable=False),
        sa.Column("step_no", sa.Integer(), nullable=False),
        sa.Column("label", sa.Unicode(length=64), nullable=False),
        sa.Column("updated_by", sa.Unicode(length=255), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("site", "domain", "step_group", "step_no", name="uq_scada_step_label"),
    )

    now = datetime.now(timezone.utc)

    equipment_tbl = sa.table(
        "scada_equipment",
        sa.column("id"), sa.column("site"), sa.column("domain"), sa.column("equipment_id"),
        sa.column("name"), sa.column("step_group"), sa.column("sort_order"),
        sa.column("updated_by"), sa.column("updated_at"),
    )
    step_label_tbl = sa.table(
        "scada_step_label",
        sa.column("id"), sa.column("site"), sa.column("domain"), sa.column("step_group"),
        sa.column("step_no"), sa.column("label"), sa.column("updated_by"), sa.column("updated_at"),
    )

    op.bulk_insert(equipment_tbl, [
        {"id": str(uuid.uuid4()), "site": SITE, "domain": DOMAIN, "updated_by": None,
         "updated_at": now, **row}
        for row in EQUIPMENT_SEED
    ])
    op.bulk_insert(step_label_tbl, [
        {"id": str(uuid.uuid4()), "site": SITE, "domain": DOMAIN, "updated_by": None,
         "updated_at": now, **row}
        for row in STEP_LABEL_SEED
    ])


def downgrade() -> None:
    op.drop_table("scada_step_label")
    op.drop_table("scada_equipment")
