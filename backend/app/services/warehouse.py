"""Nghiệp vụ kho: nhập/xuất/hoàn/sang ngang + tồn/thẻ kho/hạn dùng/báo cáo."""

import re
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from ..audit import record_audit
from ..common import GenealogyRelation, LotStatus, Role, execute_in_chunks, lock_for_update, new_id, utcnow
from ..errors import DomainError, NotFoundError, PermissionError_
from ..models.batch_pipeline import (BatchFilterLot, BatchFilterLotMaterialUsage, BatchFilterOrder, BatchPackLot,
                                     BatchPackLotMaterialUsage)
from ..models.batches import BatchExecution
from ..models.brewing import BrewOrder
from ..models.master import Material
from ..models.materials import GenealogyEdge, MaterialLocation, MaterialLot
from ..models.materials_ext import Dispense, DispenseLine
from ..models.quality import Deviation, QualityResult
from ..models.warehouse import (FactoryLocation, IncomingFactoryTransfer, MaterialRequest, MaterialRequestLine,
                                SangNgangRequest, StockCount, StockCountLine, StockMovement, TransferKcPxRequest,
                                TransferPxRequest)
from ..security import User, has_scope, require_perm, require_role, require_scope
from . import bom
from .opening_balance_import import parse_opening_balance_sheet
from .qc_catalog import requires_kcs_hold


def _move(db, mtype, lot, quantity, user, ts=None, **kw):
    # created_at LUÔN là utcnow() thật — ts mới là ngày hiệu lực có thể khai lùi (xem model).
    mv = StockMovement(movement_id=new_id(), movement_type=mtype,
                       material_id=lot.material_id, lot_id=lot.lot_id, lot_code=lot.lot_code,
                       quantity=quantity, uom=lot.uom, actor=user.username, ts=ts or utcnow(),
                       created_at=utcnow(), **kw)
    db.add(mv)
    return mv


def _next_lot_code(db: Session, year: int) -> str:
    """Mã lô tự sinh tăng dần theo năm (VD 2026-00001) — năm sau đánh lại từ 1
    (mirror BatchExecution.batch_code per-year numbering)."""
    count = db.execute(select(func.count()).select_from(MaterialLot)
                       .where(MaterialLot.lot_year == year)).scalar_one()
    while True:
        count += 1
        code = f"{year}-{count:05d}"
        exists = db.execute(select(MaterialLot.lot_id).where(
            MaterialLot.lot_year == year, MaterialLot.lot_code == code)
            .limit(1)).scalar_one_or_none()
        if not exists:
            return code


def any_material_locations_declared(db: Session) -> bool:
    """Danh mục vị trí Kho công ty đã có ít nhất 1 vị trí hay chưa — dùng để chỉ bắt buộc chọn
    vị trí lúc nhập SAU KHI admin đã bắt đầu khai báo danh mục (tránh vấn đề con-gà-quả-trứng:
    nếu bắt buộc ngay từ đầu khi danh mục còn trống thì không ai nhập kho được nữa). CHỈ đếm vị
    trí scope="cong_ty"/"ca_hai" — 1 vị trí khai riêng cho Kho phân xưởng (scope="phan_xuong")
    không được tính, kẻo khoá luôn màn nhập kho công ty dù chưa khai vị trí nào cho kho đó."""
    return db.execute(select(func.count()).select_from(MaterialLocation)
                      .where(MaterialLocation.scope.in_(("cong_ty", "ca_hai")))).scalar() > 0


_LOCATION_SCOPES = ("cong_ty", "phan_xuong", "ca_hai")


def list_material_locations(db: Session) -> list[dict]:
    locs = db.execute(select(MaterialLocation).order_by(MaterialLocation.code)).scalars().all()
    used_ct = dict(db.execute(
        select(MaterialLot.location_id, func.count())
        .where(MaterialLot.location_id.isnot(None), MaterialLot.quantity != 0)
        .group_by(MaterialLot.location_id)).all())
    used_px = dict(db.execute(
        select(MaterialLot.workshop_location_id, func.count())
        .where(MaterialLot.workshop_location_id.isnot(None), MaterialLot.quantity != 0)
        .group_by(MaterialLot.workshop_location_id)).all())
    return [{"loc_id": l.loc_id, "code": l.code, "name": l.name, "zone": l.zone, "active": l.active,
             "scope": l.scope, "lot_count": used_ct.get(l.loc_id, 0) + used_px.get(l.loc_id, 0)} for l in locs]


def create_material_location(db: Session, payload: dict, user: User) -> MaterialLocation:
    require_perm(user, "master.manage")
    if payload.get("scope") not in _LOCATION_SCOPES:
        raise DomainError(f"Phạm vi sử dụng không hợp lệ — phải là 1 trong {_LOCATION_SCOPES}.")
    if db.execute(select(MaterialLocation).where(MaterialLocation.code == payload["code"])).scalar_one_or_none():
        raise DomainError(f"Mã vị trí '{payload['code']}' đã tồn tại.")
    loc = MaterialLocation(loc_id=new_id(), **payload)
    db.add(loc)
    record_audit(db, entity_type="material_location", entity_id=loc.loc_id, action="create", actor=user,
                after={"code": loc.code, "name": loc.name, "scope": loc.scope})
    db.commit()
    db.refresh(loc)
    return loc


def update_material_location(db: Session, loc_id: str, payload: dict, user: User) -> MaterialLocation:
    require_perm(user, "master.manage")
    loc = db.get(MaterialLocation, loc_id)
    if not loc:
        raise NotFoundError("Vị trí không tồn tại.")
    if payload.get("scope") is not None and payload["scope"] not in _LOCATION_SCOPES:
        raise DomainError(f"Phạm vi sử dụng không hợp lệ — phải là 1 trong {_LOCATION_SCOPES}.")
    for k, v in payload.items():
        if v is not None:
            setattr(loc, k, v)
    record_audit(db, entity_type="material_location", entity_id=loc.loc_id, action="update", actor=user,
                after={"code": loc.code, "name": loc.name, "scope": loc.scope})
    db.commit()
    db.refresh(loc)
    return loc


def delete_material_location(db: Session, loc_id: str, user: User) -> None:
    require_perm(user, "master.manage")
    loc = db.get(MaterialLocation, loc_id)
    if not loc:
        raise NotFoundError("Vị trí không tồn tại.")
    used = db.execute(select(func.count()).select_from(MaterialLot).where(
        or_(MaterialLot.location_id == loc_id, MaterialLot.workshop_location_id == loc_id),
        MaterialLot.quantity != 0)).scalar() or 0
    if used:
        raise DomainError(f"Vị trí {loc.code} đang chứa {used} lô NVL — không thể xóa.")
    # Lô đã RỖNG (quantity==0) vẫn giữ location_id/workshop_location_id trỏ tới vị trí này →
    # MSSQL enforce FK chặn DELETE (SQLite bỏ qua). Gỡ tham chiếu (an toàn vì lô hết tồn) +
    # flush TRƯỚC khi xóa vị trí — xem DEPLOY-CONTRACT lớp con-ẩn.
    db.execute(update(MaterialLot).where(MaterialLot.location_id == loc_id).values(location_id=None))
    db.execute(update(MaterialLot).where(MaterialLot.workshop_location_id == loc_id)
              .values(workshop_location_id=None))
    # TransferKcPxRequest.workshop_location_id được gán VĨNH VIỄN lúc duyệt (approve_transfer_
    # kcpx_request) làm bản ghi lịch sử — không bao giờ tự null lại sau đó, khác MaterialLot ở
    # trên (di chuyển được). Bỏ sót thì xóa 1 vị trí kho phân xưởng đã từng dùng để duyệt nhận
    # hàng sẽ vỡ FK trên MSSQL dù MaterialLot không còn lô nào ở vị trí đó (2026-09-03, audit
    # Kho công ty/phân xưởng).
    db.execute(update(TransferKcPxRequest).where(TransferKcPxRequest.workshop_location_id == loc_id)
              .values(workshop_location_id=None))
    db.flush()
    record_audit(db, entity_type="material_location", entity_id=loc.loc_id, action="delete", actor=user,
                before={"code": loc.code, "name": loc.name})
    db.delete(loc)
    db.commit()


def relocate_lot(db: Session, lot_id: str, location_id: str, user: User) -> dict:
    """Đổi vị trí cất của 1 lô NVL đang ở Kho công ty sang vị trí khác trong danh mục — dùng
    khi thủ kho sắp xếp lại kho trong quá trình làm việc (khác receive(), vốn chỉ gán vị trí
    LÚC nhập lô mới). Không đổi `location` (tầng kho Kho công ty/Kho phân xưởng) — chỉ đổi vị
    trí cụ thể trong cùng tầng, mirror WMS putaway()."""
    require_perm(user, "warehouse.receive")
    lot = _lot(db, lot_id)
    if _is_workshop_location(lot.location):
        raise DomainError(f"Lô {lot.lot_code} đang ở Kho phân xưởng — dùng chức năng đổi vị trí "
                          "kho phân xưởng riêng (xem relocate_lot_workshop).")
    _assert_location_scope(user, lot.location)
    loc = db.get(MaterialLocation, location_id)
    if not loc or loc.scope not in ("cong_ty", "ca_hai"):
        raise NotFoundError("Vị trí không tồn tại hoặc không dùng được cho Kho công ty.")
    before = lot.location_id
    lot.location_id = loc.loc_id
    record_audit(db, entity_type="lot", entity_id=lot.lot_id, action="relocate", actor=user,
                before={"location_id": before}, after={"location_id": loc.loc_id, "location_code": loc.code})
    db.commit()
    return {"lot_id": lot.lot_id, "lot_code": lot.lot_code, "location_id": loc.loc_id, "location_code": loc.code}


def relocate_lot_workshop(db: Session, lot_id: str, workshop_location_id: str, user: User) -> dict:
    """Gán/đổi vị trí cất của 1 lô NVL đang ở Kho phân xưởng — mirror relocate_lot (Kho công
    ty), dùng chung danh mục MaterialLocation (lọc scope="phan_xuong"/"ca_hai"). Cho phép gán vị
    trí cho lô CHƯA có vị trí (lô đến từ Xuất sang ngang/Nhập tồn đầu/lô cũ trước khi có danh
    mục — workshop_location_id vẫn NULL) hoặc đổi sang vị trí khác khi sắp xếp lại kho."""
    require_perm(user, "warehouse.receive")
    lot = _lot(db, lot_id)
    if not _is_workshop_location(lot.location):
        raise DomainError(f"Lô {lot.lot_code} không ở Kho phân xưởng — chỉ đổi vị trí được lô "
                          "đang ở kho phân xưởng.")
    _assert_location_scope(user, lot.location)
    loc = db.get(MaterialLocation, workshop_location_id)
    if not loc or loc.scope not in ("phan_xuong", "ca_hai"):
        raise NotFoundError("Vị trí không tồn tại hoặc không dùng được cho Kho phân xưởng.")
    before = lot.workshop_location_id
    lot.workshop_location_id = loc.loc_id
    record_audit(db, entity_type="lot", entity_id=lot.lot_id, action="relocate_workshop", actor=user,
                before={"workshop_location_id": before},
                after={"workshop_location_id": loc.loc_id, "location_code": loc.code})
    db.commit()
    return {"lot_id": lot.lot_id, "lot_code": lot.lot_code, "workshop_location_id": loc.loc_id,
            "location_code": loc.code}


def receive(db: Session, payload: dict, user: User) -> dict:
    """Nhập kho: tạo lô mới hoặc cộng vào lô hiện có (cùng vật tư + cùng mã lô)."""
    require_perm(user, "warehouse.receive")
    if payload.get("is_opening_balance"):
        # Nhập tồn đầu (nạp số dư ban đầu khi triển khai hệ thống, không qua nhận hàng NCC
        # thật) — CHỈ ADMIN, khác nhập kho thường vốn mở cho thủ kho (Role.OPERATOR trở lên).
        require_role(user, Role.ADMIN)
    # round ngay từ đầu: giá trị đọc từ Excel/form có thể đã mang sẵn nhiễu số thực nhị phân
    # (VD ô Excel do công thức/paste tạo ra lưu thành 918.9700000000003 thay vì 918.97) — trước
    # đây chỉ nhánh CỘNG DỒN vào lô đã có (bên dưới) làm tròn, còn nhánh TẠO LÔ MỚI (đa số các
    # dòng import tồn đầu, vì luôn tạo lô mới) giữ nguyên qty thô, khiến StockMovement.quantity
    # và MaterialLot.quantity lưu số lẻ vô nghĩa (phát hiện 2026-09-28, import tồn đầu kho PX).
    qty = round(float(payload["quantity"]), 4)
    if qty <= 0:
        raise DomainError("Số lượng nhập phải > 0.")
    now = utcnow()
    received_at = payload.get("received_at")
    if received_at:
        received_dt = datetime.fromisoformat(received_at) if isinstance(received_at, str) else received_at
        if received_dt.tzinfo is None:
            received_dt = received_dt.replace(tzinfo=now.tzinfo)
        if received_dt > now:
            raise DomainError("Ngày nhập không được sau thời điểm hiện tại.")
        # Tồn đầu (nạp số dư ban đầu khi triển khai hệ thống) hợp lệ với ngày rất xa trong quá
        # khứ — giới hạn 15 ngày chỉ áp dụng cho nhập kho thường (tránh gõ nhầm ngày).
        if not payload.get("is_opening_balance") and received_dt < now - timedelta(days=15):
            raise DomainError("Ngày nhập không được quá 15 ngày trước thời điểm hiện tại.")
    else:
        received_dt = now
    year = received_dt.year
    lot_code = payload.get("lot_code") or None
    material_id = payload.get("material_id")
    location = payload.get("location") or "Kho công ty"
    # (lot_year, lot_code) không còn là duy nhất TOÀN HỆ THỐNG kể từ khi 1 lô được phép có nhiều
    # dòng ở nhiều kho (xem models/materials.py::MaterialLot, uq_material_lot_year_code_location)
    # — phải tra theo đúng mã lô trước, kiểm tra KHỚP vật tư trên TẤT CẢ dòng cùng mã (không chỉ
    # dòng khớp kho — trước đây chỉ khớp theo lot_code mà bỏ qua vật tư, nên nhập trùng mã lô của
    # vật tư khác sẽ âm thầm cộng nhầm vào lô của vật tư đó, bug thực tế), rồi mới lọc đúng dòng
    # khớp `location` để quyết định cộng dồn hay tách dòng mới (dùng LẠI cùng lot_code, mirror
    # _transfer_lot — nhập kho trùng mã ở kho KHÁC là trường hợp hiếm nhưng vẫn phải nhất quán).
    lot = None
    if lot_code:
        # lock_for_update(): khóa THẬT hàng ngay TRƯỚC khi đọc lot.quantity để cộng dồn — 2
        # request nhập cùng lô gần như đồng thời (VD import Excel song song) có thể cùng đọc
        # quantity cũ (2026-09-03, audit Kho công ty/phân xưởng).
        siblings = db.execute(lock_for_update(select(MaterialLot).where(
            MaterialLot.lot_year == year, MaterialLot.lot_code == lot_code), MaterialLot)).scalars().all()
        for s in siblings:
            if s.material_id != material_id:
                raise DomainError(f"Mã lô '{lot_code}' đã dùng cho vật tư khác trong năm {year} — "
                                  "nhập mã lô khác hoặc để trống để hệ thống tự sinh.")
        lot = next((s for s in siblings if s.location == location), None)
    if lot:
        _assert_location_scope(user, lot.location)
        # round: lot.quantity là số dư CỘNG DỒN qua nhiều lần nhập/xuất/điều chuyển — không làm
        # tròn lại mỗi lần sẽ trôi dần nhị phân theo thời gian, mirror cách sửa _convert_member_qty
        # (services/brew_order.py) và on_hand_bbt/on_hand_cct (routers/brewing.py).
        lot.quantity = round(lot.quantity + qty, 4)
        # Cộng dồn thêm 1 đợt hàng vào lô đã tồn tại (kể cả lô đã Released) — vật tư có chỉ
        # tiêu bắt buộc HOẶC thuộc nhóm Nguyên liệu chính/phụ phải quay lại HOLD chờ KCS khai
        # báo/duyệt lại cho đợt hàng mới này, không được coi là "đã qua QC" chỉ vì đợt hàng
        # trước của cùng mã lô đã được duyệt.
        if lot.material_id and requires_kcs_hold(db, lot.material_id):
            lot.status = LotStatus.ON_HOLD.value
        elif lot.status == LotStatus.CONSUMED.value:
            lot.status = LotStatus.AVAILABLE.value
    else:
        _assert_location_scope(user, location)
        # Bắt buộc chọn vị trí cất (khi tạo lô MỚI tại Kho công ty) được kiểm tra ở tầng router
        # (routers/warehouse.py::receive), không phải ở đây — vì receive() còn được gọi trực
        # tiếp từ import_opening_balance_materials (nhập tồn đầu hàng loạt qua Excel, chưa có
        # cột vị trí trong mẫu import) và từ nhiều test fixture chỉ dùng receive() làm bước dựng
        # sẵn tồn kho, không phải để kiểm thử chính bản thân việc nhập kho.
        expiry = payload.get("expiry")
        uom = payload.get("uom", "kg")
        # Rà soát 2026-12, lỗi #15 "ultrareview" (CEO đọc được): trước đây nhận thẳng `uom` từ
        # request không kiểm tra gì — frontend hiện readonly ở mọi màn hình nhập tay (ép khớp
        # Material.uom), nhưng đó chỉ là ràng buộc UI; gọi thẳng API với `uom` tuỳ ý (kể cả chứa
        # mã độc HTML/script — xem app.js, 19 chỗ hiển thị `uom` thẳng không esc()) vẫn lưu được
        # vĩnh viễn vào MaterialLot.uom. Vật tư đã xác định (material_id khớp bản ghi thật) thì
        # `uom` gửi lên PHẢI khớp Material.uom — không tin thẳng request.
        if material_id:
            material = db.get(Material, material_id)
            if material and uom != material.uom:
                raise DomainError(
                    f"Đơn vị tính '{uom}' không khớp đơn vị đã khai báo của vật tư ({material.uom}).")
        lot = MaterialLot(lot_id=new_id(), lot_code=lot_code or _next_lot_code(db, year), lot_year=year,
                          material_id=material_id, lot_type=payload.get("lot_type", "material"),
                          supplier_lot=payload.get("supplier_lot"), supplier_id=payload.get("supplier_id"),
                          unit_price=payload.get("unit_price"), kcs_lot_no=payload.get("kcs_lot_no"),
                          quantity=qty, uom=uom, status=LotStatus.AVAILABLE.value,
                          expiry=datetime.fromisoformat(expiry) if isinstance(expiry, str) else expiry,
                          location=location, location_id=payload.get("location_id"), created_at=received_dt)
        db.add(lot)
        db.flush()
        # Nguyên liệu có gán nhóm chỉ tiêu bắt buộc, HOẶC thuộc nhóm Nguyên liệu chính/phụ (dù
        # chưa gán chỉ tiêu nào) → lô mới phải HOLD chờ khai báo + KCS duyệt (tối thiểu bằng Số
        # lô KCS/Số LOT nhà cung cấp) trước khi được coi là đã nhập kho nhà máy chính thức.
        if lot.material_id and requires_kcs_hold(db, lot.material_id):
            lot.status = LotStatus.ON_HOLD.value
    mv = _move(db, "receipt", lot, qty, user, ts=received_dt, location_to=lot.location,
              reason=payload.get("reason"), ref_doc=payload.get("ref_doc"))
    record_audit(db, entity_type="lot", entity_id=lot.lot_id, action="receipt", actor=user,
                 after={"lot_code": lot.lot_code, "quantity": qty})
    db.commit()
    db.refresh(mv)
    return {"lot_id": lot.lot_id, "lot_code": lot.lot_code, "on_hand": lot.quantity, "uom": lot.uom,
            "status": lot.status, "movement_id": mv.movement_id}


def _lot_used(db: Session, lot_id: str) -> bool:
    """Lô đã "dùng" nếu (a) có bất kỳ StockMovement KHÔNG PHẢI receipt nào tham chiếu (issue/
    return/transfer nguyên lô) — đi qua issue()/_move() nên luôn để lại 1 StockMovement non-
    receipt; HOẶC (b) có bất kỳ GenealogyEdge nào xuất phát TỪ lô này (from_type="lot",
    from_id=lot_id) — bắt 2 loại "dùng" KHÔNG hề ghi StockMovement nào cả: tiêu thụ cho mẻ sản
    xuất (services/batches.py::consume_lot chỉ ghi GenealogyEdge(relation=consume), tương tự
    filter/pack lot material usage) VÀ tách một phần lô (_transfer_lot nhánh cộng-dồn-vào-
    sibling/tách-dòng-mới bên dưới: StockMovement("transfer") ghi lot_id của LÔ ĐÍCH, không phải
    lô gốc đang tách — chỉ GenealogyEdge(relation=split, from_id=lô gốc) mới ghi nhận đúng lô
    gốc). CẦN CẢ HAI điều kiện (OR), không thay (a) bằng (b): issue()/return_stock()/nhánh
    chuyển-nguyên-lô của _transfer_lot() chỉ ghi StockMovement, KHÔNG ghi GenealogyEdge — bỏ (a)
    sẽ làm lọt lại đúng lớp lỗi đang vá (rà soát 2026-12, lỗi #2 - "ultrareview" CEO đọc được:
    "_lot_used bỏ sót tách lô, sửa/xóa phiếu nhập làm sai tồn")."""
    has_movement = db.execute(select(func.count()).select_from(StockMovement).where(
        StockMovement.lot_id == lot_id, StockMovement.movement_type != "receipt")).scalar_one() > 0
    if has_movement:
        return True
    return db.execute(select(func.count()).select_from(GenealogyEdge).where(
        GenealogyEdge.from_type == "lot", GenealogyEdge.from_id == lot_id)).scalar_one() > 0


def _lot_touched_since(db: Session, lot_id: str, since_movement_id: str) -> bool:
    """Lô đã bị động tới THÊM (issue/transfer/adjust khác) SAU một giao dịch cụ thể (KHÁC bản
    thân giao dịch đó) — dùng cho các hàm "Hoàn tác" mà chính giao dịch đang hoàn tác cũng là 1
    StockMovement non-receipt trên lô đó, nên không thể dùng `_lot_used` thẳng (luôn đúng do
    chính nó). Dùng khi hoàn tác 1 điều chuyển/xuất sang ngang — nếu lô ở kho đích đã bị dùng
    tiếp SAU khi nó tới đó (VD thủ kho đã xuất/điều chuyển tiếp phần vừa nhận), hoàn tác về vị
    trí cũ sẽ làm sai lệch tồn 2 đầu, không thể cho hoàn tác nữa (yêu cầu người dùng 2026-09-21:
    "nếu đã dùng rồi thì không thể xóa, hoàn tác, hay sửa")."""
    since_mv = db.get(StockMovement, since_movement_id)
    if not since_mv:
        return False
    n = db.execute(select(func.count()).select_from(StockMovement).where(
        StockMovement.lot_id == lot_id, StockMovement.movement_type != "receipt",
        StockMovement.movement_id != since_movement_id,
        StockMovement.created_at > since_mv.created_at)).scalar_one()
    return n > 0


def update_receipt(db: Session, movement_id: str, payload: dict, user: User) -> dict:
    """Sửa 1 lượt nhập kho (StockMovement type=receipt) — CHỈ khi lô liên quan CHƯA bị dùng
    (chưa xuất/chuyển/tiêu thụ) — lúc đó lot.quantity vẫn đúng bằng tổng các lượt receipt nên
    sửa số lượng vẫn an toàn (không làm sai lệch số đã xuất trước đó)."""
    require_perm(user, "warehouse.receive")
    mv = db.get(StockMovement, movement_id)
    if not mv or mv.movement_type != "receipt":
        raise NotFoundError("Không tìm thấy lượt nhập kho này.")
    lot = _lock_lot(db, mv.lot_id)
    if _lot_used(db, lot.lot_id):
        raise DomainError(f"Lô {lot.lot_code} đã được sử dụng (xuất/chuyển/tiêu thụ) — không thể sửa nhập kho.")
    new_qty = payload.get("quantity")
    if new_qty is not None:
        new_qty = float(new_qty)
        if new_qty <= 0:
            raise DomainError("Số lượng phải > 0.")
        lot = _adjust_lot_quantity_atomic(db, lot.lot_id, new_qty - mv.quantity)
        mv.quantity = new_qty
    if "supplier_id" in payload:
        lot.supplier_id = payload["supplier_id"]
    if "unit_price" in payload:
        lot.unit_price = payload["unit_price"]
    if "kcs_lot_no" in payload:
        lot.kcs_lot_no = payload["kcs_lot_no"]
    if "supplier_lot" in payload:
        lot.supplier_lot = payload["supplier_lot"]
    if "expiry" in payload:
        expiry = payload["expiry"]
        lot.expiry = datetime.fromisoformat(expiry) if isinstance(expiry, str) else expiry
    if "reason" in payload:
        mv.reason = payload["reason"]
    record_audit(db, entity_type="stock_movement", entity_id=mv.movement_id, action="update_receipt",
                 actor=user, after={"quantity": mv.quantity, "lot_code": lot.lot_code})
    db.commit()
    return {"movement_id": mv.movement_id, "lot_id": lot.lot_id, "quantity": mv.quantity, "on_hand": lot.quantity}


def delete_receipt(db: Session, movement_id: str, user: User) -> dict:
    """Xóa 1 lượt nhập kho — CHỈ khi lô CHƯA bị dùng và CHƯA khai báo/duyệt chỉ tiêu chất lượng
    nào (còn QualityResult hoặc Deviation trỏ tới lô là chặn hẳn, không cascade xóa theo —
    dữ liệu QC đã ghi nhận thì lượt nhập tạo ra lô đó không còn được coi là "nhập nhầm" nữa).
    Nếu qua được cả 2 điều kiện, trừ đúng số lượng của lượt này khỏi tồn lô; nếu đây là lượt
    receipt DUY NHẤT của lô (không còn receipt nào khác), xóa luôn MaterialLot (chắc chắn
    không còn QC nào tham chiếu tới, vừa kiểm tra ở trên)."""
    require_perm(user, "warehouse.receive")
    mv = db.get(StockMovement, movement_id)
    if not mv or mv.movement_type != "receipt":
        raise NotFoundError("Không tìm thấy lượt nhập kho này.")
    lot = _lock_lot(db, mv.lot_id)
    if _lot_used(db, lot.lot_id):
        raise DomainError(f"Lô {lot.lot_code} đã được sử dụng (xuất/chuyển/tiêu thụ) — không thể xóa nhập kho.")
    has_qc = db.execute(select(func.count()).select_from(QualityResult).where(
        QualityResult.scope_type == "lot", QualityResult.scope_id == lot.lot_id)).scalar_one() > 0
    has_dev = db.execute(select(func.count()).select_from(Deviation).where(
        Deviation.scope_type == "lot", Deviation.scope_id == lot.lot_id)).scalar_one() > 0
    if has_qc or has_dev:
        raise DomainError(f"Lô {lot.lot_code} đã được khai báo/duyệt chỉ tiêu chất lượng — không thể xóa nhập kho.")
    lot = _adjust_lot_quantity_atomic(db, lot.lot_id, -mv.quantity)
    remaining_receipts = db.execute(select(func.count()).select_from(StockMovement).where(
        StockMovement.lot_id == lot.lot_id, StockMovement.movement_type == "receipt",
        StockMovement.movement_id != mv.movement_id)).scalar_one()
    record_audit(db, entity_type="stock_movement", entity_id=mv.movement_id, action="delete_receipt",
                 actor=user, before={"quantity": mv.quantity, "lot_code": lot.lot_code})
    # Dọn đề nghị "Xuất sang ngang" con TRƯỚC khi xóa StockMovement/lô (autoflush=False nên phải
    # tự xếp con-trước-cha). Tới được đây thì request chỉ có thể pending/rejected — nếu đã duyệt
    # thì transfer() để lại StockMovement non-receipt và _lot_used đã chặn ở trên. MSSQL enforce
    # 2 FK (SQLite bỏ qua), cả hai đều trỏ tới thứ sắp bị xóa nên phải xóa request trước:
    #   • sang_ngang_request.receipt_movement_id → stock_movement  ⇒ trước db.delete(mv)   (LUÔN)
    #   • sang_ngang_request.lot_id              → material_lot     ⇒ trước db.delete(lot)  (khi xóa lô)
    reqs = {r.request_id: r for r in db.execute(select(SangNgangRequest).where(
        SangNgangRequest.receipt_movement_id == mv.movement_id)).scalars().all()}
    if remaining_receipts == 0:
        for r in db.execute(select(SangNgangRequest).where(
                SangNgangRequest.lot_id == lot.lot_id)).scalars().all():
            reqs[r.request_id] = r
    for req in reqs.values():
        record_audit(db, entity_type="sang_ngang_request", entity_id=req.request_id,
                     action="delete", actor=user, before={"lot_id": req.lot_id, "status": req.status})
        db.delete(req)
    if remaining_receipts == 0:
        # Lô sắp bị xóa THẬT (không còn receipt nào khác) — 4 bảng con khác cũng có FK NOT NULL
        # (hoặc nullable nhưng vẫn enforce khi có giá trị) tới material_lot mà _lot_used() không
        # phát hiện được (lô "chưa dùng" theo StockMovement vẫn có thể còn các bản ghi này ở
        # trạng thái pending/rejected/gợi ý-chưa-fulfill): TransferPxRequest.lot_id,
        # TransferKcPxRequest.lot_id (mirror SangNgangRequest — tới được đây chỉ có thể pending/
        # rejected, vì đã duyệt thì transfer() để lại StockMovement non-receipt bị _lot_used chặn
        # ở trên), MaterialRequestLine.preferred_lot_id (chỉ là gợi ý FIFO chưa fulfill, gỡ tham
        # chiếu chứ không xóa cả dòng phiếu), StockCountLine.lot_id (dòng snapshot kiểm kê, không
        # còn lô để đối chiếu thì xóa luôn dòng đó) — vỡ FK 547 trên MSSQL nếu bỏ sót
        # (2026-09-03, audit Kho công ty/phân xưởng).
        for r in db.execute(select(TransferPxRequest).where(
                TransferPxRequest.lot_id == lot.lot_id)).scalars().all():
            record_audit(db, entity_type="transfer_px_request", entity_id=r.request_id,
                        action="delete", actor=user, before={"lot_id": r.lot_id, "status": r.status})
            db.delete(r)
        for r in db.execute(select(TransferKcPxRequest).where(
                TransferKcPxRequest.lot_id == lot.lot_id)).scalars().all():
            record_audit(db, entity_type="transfer_kcpx_request", entity_id=r.request_id,
                        action="delete", actor=user, before={"lot_id": r.lot_id, "status": r.status})
            db.delete(r)
        db.execute(update(MaterialRequestLine).where(MaterialRequestLine.preferred_lot_id == lot.lot_id)
                  .values(preferred_lot_id=None))
        for line in db.execute(select(StockCountLine).where(
                StockCountLine.lot_id == lot.lot_id)).scalars().all():
            db.delete(line)
    db.flush()
    db.delete(mv)
    db.flush()
    lot_deleted = False
    if remaining_receipts == 0:
        db.delete(lot)
        lot_deleted = True
    db.commit()
    return {"deleted": True, "lot_deleted": lot_deleted}


def import_opening_balance_materials(db: Session, content: bytes, location: str, user: User) -> dict:
    """Import Excel hàng loạt tồn đầu kho NVL (Kho công ty/Kho phân xưởng) — CHỈ ADMIN. Mẫu 4
    cột bắt buộc: NGÀY NHẬP, MÃ VẬT TƯ, LÔ, SỐ LƯỢNG + 1 cột tuỳ chọn SỐ LÔ KCS (có thể bỏ
    trống). Mỗi dòng hợp lệ gọi lại receive() với is_opening_balance=True để tái dùng toàn bộ
    nghiệp vụ (sinh mã lô nếu để trống, hold chờ KCS nếu vật tư có chỉ tiêu bắt buộc, ghi
    StockMovement/audit) — receive() tự commit từng dòng nên 1 dòng lỗi không làm mất các dòng
    đã nhập thành công trước đó."""
    require_role(user, Role.ADMIN)
    rows = parse_opening_balance_sheet(content, "MÃ VẬT TƯ", optional_headers={"kcs_lot_no": "SỐ LÔ KCS"})
    created, failed = [], []
    for r in rows:
        if r["error"]:
            failed.append({"row": r["row"], "reason": r["error"]})
            continue
        material = db.execute(select(Material).where(Material.code == r["ma"])).scalar_one_or_none()
        if not material:
            failed.append({"row": r["row"], "reason": f"Không tìm thấy vật tư mã '{r['ma']}'."})
            continue
        try:
            result = receive(db, {
                "material_id": material.material_id, "quantity": r["so_luong"], "uom": material.uom,
                "location": location, "lot_code": r["lo"] or None, "kcs_lot_no": r["kcs_lot_no"],
                "received_at": r["ngay_nhap"].isoformat() if r["ngay_nhap"] else None,
                "reason": "Nhập tồn đầu (import Excel)", "is_opening_balance": True,
            }, user)
        except DomainError as e:
            failed.append({"row": r["row"], "reason": str(e)})
            continue
        created.append({"row": r["row"], "material_code": material.code, **result})
    return {"created": created, "failed": failed, "total": len(rows)}


def return_stock(db: Session, lot_id: str, quantity: float, user: User, reason: str = None,
                  skip_perm_check: bool = False, ts=None) -> dict:
    """Nhập hoàn kho: trả vật tư chưa dùng về lô. skip_perm_check=True khi gọi nội bộ từ
    undo_issue() với skip_perm_check=True (xem đó).

    `ts` (tuỳ chọn, rà soát 2026-12, lỗi #9 "ultrareview"): ngày hiệu lực của StockMovement
    "return" — mặc định utcnow() thật nếu không truyền (form "Nhập hoàn kho" tay, routers/
    warehouse.py). `undo_issue` truyền lại `mv.ts` (ngày hiệu lực GỐC của giao dịch xuất đang
    hoàn, có thể đã khai lùi ngày qua issue(issued_at=...)) — nếu không, cặp xuất/hoàn trả
    KHÔNG triệt tiêu nhau khi dựng lại tồn as-of cho các mốc GIỮA ngày xuất gốc và ngày hoàn tác
    thật, báo tồn THIẾU OAN trong suốt khoảng đó (mirror đúng lớp lỗi đã vá ở undo_fulfill_line/
    undo_transfer_px_request, xem _transfer_lot's `ts`)."""
    if not skip_perm_check:
        require_perm(user, "warehouse.issue")
    lot = _lock_lot(db, lot_id)
    _assert_location_scope(user, lot.location)
    if quantity <= 0:
        raise DomainError("Số lượng hoàn phải > 0.")
    lot = _adjust_lot_quantity_atomic(db, lot.lot_id, quantity)
    if lot.status == LotStatus.CONSUMED.value:
        lot.status = LotStatus.AVAILABLE.value
    mv = _move(db, "return", lot, quantity, user, ts=ts, location_to=lot.location, reason=reason)
    record_audit(db, entity_type="lot", entity_id=lot.lot_id, action="return", actor=user,
                 after={"quantity": quantity})
    db.commit()
    db.refresh(mv)
    return {"lot_id": lot.lot_id, "on_hand": lot.quantity, "movement_id": mv.movement_id}


def issue(db: Session, lot_id: str, quantity: float, user: User, mode: str = "tu_do",
          reason: str = None, ref_doc: str = None, destination_factory_id: str = None,
          skip_perm_check: bool = False, issued_at=None) -> dict:
    """Xuất kho tự do (không qua phiếu đề nghị), trả nhà cung cấp (mode="tra_ncc"), hoặc điều
    chuyển sang nhà máy khác (mode="dieu_chuyen_nha_may", destination_factory_id bắt buộc).
    skip_perm_check=True dành cho lệnh gọi NỘI BỘ từ tiêu thụ NVL cho mẻ nấu/mẻ lọc (xem
    routers/brewing.py::add_brew_material/add_filter_material) — router đó đã tự gate bằng
    "batch.execute" (vận hành nhà máy tiêu thụ NVL phân xưởng cho SẢN XUẤT, không phải nghiệp
    vụ Xuất kho), không nên đòi thêm quyền "warehouse.issue" vốn dành cho thủ kho.
    issued_at (tuỳ chọn): ngày HIỆU LỰC của giao dịch xuất — cho phép khai lùi ngày không giới
    hạn (giống is_opening_balance ở receive()) vì "/warehouse/issue" (mode="tu_do") vốn đã chỉ
    ADMIN mới gọi được (routers/warehouse.py::issue). created_at (ngày tạo phiếu thật) vẫn luôn
    là utcnow() qua _move(), không đổi theo issued_at."""
    if not skip_perm_check:
        require_perm(user, "warehouse.issue")
    lot = _lock_lot(db, lot_id)
    _assert_location_scope(user, lot.location)
    if lot.status == LotStatus.ON_HOLD.value:
        raise DomainError(f"Lô {lot.lot_code} đang HOLD, không được xuất.")
    if quantity <= 0 or quantity > lot.quantity:
        raise DomainError(f"Số lượng xuất không hợp lệ (tồn {lot.quantity} {lot.uom}).")
    now = utcnow()
    issued_dt = None
    if issued_at:
        issued_dt = datetime.fromisoformat(issued_at) if isinstance(issued_at, str) else issued_at
        if issued_dt.tzinfo is None:
            issued_dt = issued_dt.replace(tzinfo=now.tzinfo)
        if issued_dt > now:
            raise DomainError("Ngày xuất không được sau thời điểm hiện tại.")
        # Chặn khai lùi ngày xuất SỚM HƠN lúc lô này thực sự có đủ tồn (cùng lớp lỗi "backdated
        # transfer trước khi nhận kho" đã vá ở fulfill_request_line, 2026-09-18) — trước đây chỉ
        # chặn ngày TƯƠNG LAI, không chặn ngày trong QUÁ KHỨ trước khi lô tồn tại, cho phép ghi
        # StockMovement("issue") ở 1 ngày mà lô còn chưa về kho (rà soát 2026-10-11, theo yêu cầu
        # người dùng). Dùng _lot_balances_as_of (không lọc kho) vì ở đây chỉ cần biết ĐÚNG lô này
        # đã có đủ số lượng tại `issued_dt` hay chưa, bất kể đang ở kho nào.
        balances, _ = _lot_balances_as_of(db, issued_dt)
        cap = balances.get(lot_id, 0.0)
        if cap + 1e-6 < quantity:
            raise DomainError(
                f"Lô {lot.lot_code} chưa đủ tồn tính đến ngày {issued_dt:%d/%m/%Y} (ngày xuất) — "
                f"chỉ có {cap:g} {lot.uom} vào thời điểm đó, không thể xuất với ngày này.")
    factory = None
    if mode == "dieu_chuyen_nha_may":
        if not destination_factory_id:
            raise DomainError("Phải chọn nhà máy đích khi điều chuyển sang nhà máy khác.")
        factory = db.get(FactoryLocation, destination_factory_id)
        if not factory or not factory.active:
            raise DomainError("Nhà máy đích không tồn tại hoặc đã ngừng hoạt động.")
    lot = _adjust_lot_quantity_atomic(db, lot.lot_id, -quantity)
    # So sánh bằng epsilon thay vì `== 0` — trừ dần bằng số thực (float) qua nhiều lần xuất có
    # thể để lại số dư cực nhỏ khác 0 tuyệt đối (VD 1e-13), khiến lô "còn hiện" trong dropdown
    # dù thực tế đã hết; dưới ngưỡng này coi như đã hết và chốt về đúng 0.
    if lot.quantity <= 1e-6:
        lot.quantity = 0.0
        lot.status = LotStatus.CONSUMED.value
    mv = _move(db, "issue", lot, quantity, user, ts=issued_dt, location_from=lot.location, mode=mode,
              reason=reason, ref_doc=ref_doc,
              destination_factory_id=factory.factory_id if factory else None)
    record_audit(db, entity_type="lot", entity_id=lot.lot_id, action="issue", actor=user,
                 after={"quantity": quantity, "mode": mode})
    db.commit()
    db.refresh(mv)
    return {"lot_id": lot.lot_id, "on_hand": lot.quantity, "movement_id": mv.movement_id}


def transfer_to_factory(db: Session, lot_id: str, quantity: float, factory_id: str, user: User,
                        reason: str = None, requested_transfer_date=None) -> dict:
    """Điều chuyển 1 lô đang ở Kho công ty sang 1 nhà máy khác — xuất NGAY (giảm tồn Kho công
    ty), tự do hoàn tác cho tới khi Trưởng phòng Kế hoạch duyệt (approve_transfer_to_factory),
    sau đó chỉ ADMIN mới hoàn tác được (xem undo_issue). `requested_transfer_date` (tuỳ chọn):
    "Ngày đề nghị điều chuyển" — dùng làm `ts` hiệu lực của StockMovement (issue() tự chặn nếu
    ở tương lai), mirror MaterialRequest.requested_receipt_date/TransferKcPxRequest.
    requested_transfer_date (yêu cầu người dùng 2026-09-16).

    Nhà máy đích CÓ khai `FactoryLocation.site_code` (cùng hệ MES, CSDL riêng — yêu cầu người
    dùng 2026-12-13): kiểm tra TRƯỚC khi trừ tồn ở đây rằng vật tư đã có trong danh mục CSDL
    đích (chặn hẳn nếu chưa — quyết định người dùng: "Chưa tồn tại thì chặn luôn", bắt đồng bộ
    Danh mục NVL trước), rồi sau khi xuất kho thành công, tạo 1 dòng IncomingFactoryTransfer
    THẬT SỰ bên CSDL đích (ghi trực tiếp qua site_registry, mirror sync_materials_to_sites) để
    Thủ kho/KCS bên đó xử lý. Nhà máy đích KHÔNG khai site_code (nhà máy ngoài hệ thống) → giữ
    nguyên hành vi cũ, chỉ là xuất kho có gắn nhãn."""
    require_perm(user, "warehouse.issue")
    lot = _lot(db, lot_id)
    if _is_workshop_location(lot.location):
        raise DomainError(f"Lô {lot.lot_code} đang ở Kho phân xưởng — chỉ điều chuyển sang nhà "
                          "máy khác được lô đang ở Kho công ty.")
    factory = db.get(FactoryLocation, factory_id)
    if not factory or not factory.active:
        raise DomainError("Nhà máy đích không tồn tại hoặc đã ngừng hoạt động.")

    from .. import site_registry
    dest_entry = site_registry.get_site(factory.site_code) if factory.site_code else None
    material = db.get(Material, lot.material_id) if lot.material_id else None
    lot_code, lot_year, lot_uom = lot.lot_code, lot.lot_year, lot.uom

    target_db = None
    if dest_entry:
        if not material:
            raise DomainError("Lô không gắn vật tư cụ thể, không điều chuyển liên kết nhà máy được.")
        target_db = dest_entry.sessionmaker()
        try:
            exists = target_db.execute(
                select(Material).where(Material.code == material.code)).scalar_one_or_none()
            if not exists:
                raise DomainError(
                    f"Vật tư '{material.code}' chưa có trong danh mục nhà máy '{dest_entry.label}' — "
                    "vào Danh mục › Nguyên vật liệu, đồng bộ sang trước khi điều chuyển.")
        except Exception:
            target_db.close()
            raise

    try:
        result = issue(db, lot_id, quantity, user, mode="dieu_chuyen_nha_may", reason=reason,
                      destination_factory_id=factory_id, issued_at=requested_transfer_date)
    except Exception:
        if target_db:
            target_db.close()
        raise

    if dest_entry:
        own_site_code = user.site_id or site_registry.default_site_code()
        own_site_label = user.site_label or site_registry.get_site(own_site_code).label
        try:
            row = IncomingFactoryTransfer(
                transfer_id=new_id(), source_site_code=own_site_code, source_site_label=own_site_label,
                source_movement_id=result["movement_id"], source_lot_code=lot_code, source_lot_year=lot_year,
                material_code=material.code, material_id=exists.material_id, quantity=quantity, uom=lot_uom,
                reason=reason, transferred_at=requested_transfer_date or utcnow(), status="pending")
            target_db.add(row)
            record_audit(target_db, entity_type="incoming_factory_transfer", entity_id=row.transfer_id,
                        action="create", actor=user,
                        after={"source_lot_code": lot_code, "material_code": material.code, "quantity": quantity},
                        reason=f"Điều chuyển từ nhà máy '{own_site_label}'")
            target_db.commit()
        finally:
            target_db.close()
    return result


def list_incoming_transfers(db: Session, status: str = None) -> list:
    stmt = select(IncomingFactoryTransfer).order_by(IncomingFactoryTransfer.created_at.desc())
    if status:
        stmt = stmt.where(IncomingFactoryTransfer.status == status)
    return db.execute(stmt).scalars().all()


def receive_incoming_transfer(db: Session, transfer_id: str, user: User, location_id: str = None) -> dict:
    """Thủ kho bấm "Nhận kho" 1 dòng chờ nhận từ nhà máy khác — tạo MaterialLot MỚI tại CSDL nhà
    máy này qua ĐÚNG receive() (mirror nhập kho NCC bình thường): mã lô mới tự sinh riêng (không
    dùng lại mã lô nguồn — (lot_year, lot_code) là không gian mã riêng của từng CSDL), tự vào
    HOLD nếu vật tư cần KCS khai chỉ tiêu + duyệt (requires_kcs_hold) — giữ tham chiếu lô nguồn
    qua `ref_doc` để truy vết (yêu cầu người dùng 2026-12-13)."""
    require_perm(user, "warehouse.receive")
    row = db.get(IncomingFactoryTransfer, transfer_id)
    if not row:
        raise NotFoundError("Dòng chờ nhận không tồn tại.")
    if row.status != "pending":
        raise DomainError(f"Dòng này đã ở trạng thái '{row.status}', không nhận lại được.")
    material = db.get(Material, row.material_id) if row.material_id else None
    if not material:
        raise DomainError(f"Vật tư '{row.material_code}' không còn tồn tại trong danh mục — liên hệ Admin.")
    ref_doc = f"Điều chuyển nội bộ từ {row.source_site_label} — lô {row.source_lot_code}"
    reason = f"Nhận điều chuyển từ {row.source_site_label}" + (f" — {row.reason}" if row.reason else "")
    result = receive(db, {
        "material_id": material.material_id, "quantity": row.quantity, "uom": row.uom,
        "location": "Kho công ty", "location_id": location_id, "reason": reason, "ref_doc": ref_doc,
    }, user)
    row.status = "received"
    row.received_lot_id = result["lot_id"]
    row.received_by = user.username
    row.received_at = utcnow()
    record_audit(db, entity_type="incoming_factory_transfer", entity_id=row.transfer_id, action="receive",
                actor=user, after={"lot_id": result["lot_id"], "lot_code": result["lot_code"]})
    db.commit()
    return {"transfer_id": row.transfer_id, **result}


def reject_incoming_transfer(db: Session, transfer_id: str, user: User, reason: str) -> dict:
    """Từ chối 1 dòng chờ nhận (hàng/SL thực tế không đúng...) — CHỈ đổi trạng thái bên ĐÍCH,
    KHÔNG tự động hoàn tồn bên nhà máy NGUỒN (2 CSDL khác nhau, không có giao dịch 2 pha) — nhà
    máy nguồn phải tự "Hoàn tác" (chỉ Admin, xem undo_issue) sau khi biết bị từ chối (quyết định
    người dùng 2026-12-13: "Cho phép đích từ chối/hủy")."""
    require_perm(user, "warehouse.receive")
    if not reason or not reason.strip():
        raise DomainError("Phải nhập lý do từ chối.")
    row = db.get(IncomingFactoryTransfer, transfer_id)
    if not row:
        raise NotFoundError("Dòng chờ nhận không tồn tại.")
    if row.status != "pending":
        raise DomainError(f"Dòng này đã ở trạng thái '{row.status}', không từ chối được.")
    row.status = "rejected"
    row.reject_reason = reason
    row.decided_by = user.username
    row.decided_at = utcnow()
    record_audit(db, entity_type="incoming_factory_transfer", entity_id=row.transfer_id, action="reject",
                actor=user, reason=reason)
    db.commit()
    return {"transfer_id": row.transfer_id, "status": row.status}


def approve_transfer_to_factory(db: Session, movement_id: str, user: User) -> dict:
    """Trưởng phòng Kế hoạch duyệt giao dịch điều chuyển sang nhà máy khác — chỉ khoá lại (đánh
    dấu đã duyệt), KHÔNG đổi số liệu tồn kho (đã trừ ngay lúc xuất). Sau khi duyệt, chỉ ADMIN
    mới "Hoàn tác" được (xem undo_issue)."""
    require_perm(user, "warehouse.transfer_approve_factory")
    mv = db.get(StockMovement, movement_id)
    if not mv:
        raise NotFoundError("Giao dịch không tồn tại.")
    if mv.mode != "dieu_chuyen_nha_may":
        raise DomainError("Chỉ duyệt được giao dịch điều chuyển sang nhà máy khác.")
    if mv.approved_by:
        raise DomainError("Giao dịch này đã được duyệt trước đó.")
    mv.approved_by = user.username
    mv.approved_at = utcnow()
    record_audit(db, entity_type="stock_movement", entity_id=mv.movement_id,
                action="approve_transfer_factory", actor=user)
    db.commit()
    db.refresh(mv)
    return {"movement_id": mv.movement_id, "approved_by": mv.approved_by, "approved_at": mv.approved_at}


def transfer(db: Session, lot_id: str, quantity: float, location_to: str, user: User,
             reason: str = None, mode: str = "sang_ngang", request_id: str = None,
             request_line_id: str = None, ts=None, reversal_of: str = None) -> dict:
    """Chuyển vị trí (không đổi tổng tồn) — entrypoint công khai, đòi `warehouse.issue`. `mode`
    phân biệt nguồn gốc giao dịch trong lịch sử: "xuat_theo_de_nghi" (công ty→phân xưởng qua đề
    nghị) | "dieu_chuyen" (phân xưởng→công ty thủ công). `ts` (tuỳ chọn): ngày hiệu lực của
    StockMovement transfer — mặc định utcnow() thật lúc thao tác nếu không truyền (VD
    fulfill_request_line truyền lại "Ngày đề nghị nhận kho" đã khai, mirror approve_sang_ngang).

    Nếu `quantity` bằng đúng tồn của lô thì đổi vị trí NGUYÊN lô đó; nếu nhỏ hơn, TÁCH một lô
    mới tại `location_to` mang đúng `quantity` (giữ nguyên lô gốc ở vị trí cũ với phần còn lại,
    nối genealogy "split" để vẫn truy xuất được về lô gốc) — trước đây hàm này luôn di chuyển
    NGUYÊN LÔ bất kể `quantity` truyền vào, khiến sổ sách ghi sai số lượng đã chuyển khi người
    dùng chỉ định chuyển một phần lô.

    `reversal_of` (tuỳ chọn): movement_id GỐC đang được hoàn tác — truyền từ undo_fulfill_line/
    undo_transfer_px_request/undo_sang_ngang để StockMovement.material_transaction_detail::
    _reversed_movement_ids ghép cặp qua FK chính xác (mirror undo_issue), thay vì phải đoán mò
    theo lot_code+số lượng — vật tư có nhiều giao dịch trùng số lượng (VD nhiều phiếu cùng rút
    đúng 25kg) dễ bị ghép NHẦM cặp hoàn tác, ẩn sai dòng khỏi Sổ chi tiết vật tư (bug thực tế
    phát hiện 2026-10-04, vật tư Cacl2 - Phần Lan/2NP10)."""
    require_perm(user, "warehouse.issue")
    return _transfer_lot(db, lot_id, quantity, location_to, user, reason, mode, request_id, request_line_id,
                         ts=ts, reversal_of=reversal_of)


def _transfer_lot(db: Session, lot_id: str, quantity: float, location_to: str, user: User,
                  reason: str = None, mode: str = "sang_ngang", request_id: str = None,
                  request_line_id: str = None, ts=None, reversal_of: str = None,
                  commit: bool = True) -> dict:
    """Logic chuyển vị trí thực sự, KHÔNG kiểm tra `warehouse.issue` — dùng cho các nơi đã tự
    xác thực quyền theo cách khác (vd approve_sang_ngang/undo_sang_ngang: thủ kho phân xưởng
    duyệt qua `warehouse.request` + phạm vi kho, không phải người cầm quyền "xuất kho" chung).

    `commit=False` (rà soát 2026-12, lỗi #7): bỏ qua `db.commit()` cuối hàm — dùng khi caller
    cần gọi hàm này NHIỀU LẦN trong 1 vòng lặp (tách 1 dòng đề nghị thành nhiều lô FIFO) rồi tự
    commit 1 LẦN DUY NHẤT sau cùng cho cả lô lẫn trạng thái dòng, tránh để lại trạng thái dở
    dang (lô 1 đã chuyển+commit thật, nhưng dòng vẫn "pending" mãi) nếu lô sau trong cùng vòng
    lặp lỗi giữa chừng — xem fulfill_request_line/undo_fulfill_line/fulfill_all_lines. Vẫn
    `db.flush()` + `db.refresh(mv)` để trả đủ movement_id/location cho caller dùng ngay trong
    transaction còn mở.
    `ts` (tuỳ chọn): ngày hiệu lực của StockMovement transfer — mặc định utcnow() thật lúc thao
    tác (không truyền); approve_sang_ngang truyền lại "Ngày xuất sang ngang" đã khai ở Kho công
    ty để tồn kho theo ngày (as-of) ở Kho phân xưởng phản ánh đúng ngày đó, thay vì ngày Thủ kho
    phân xưởng bấm Duyệt (yêu cầu người dùng 2026-09-09: "vật tư có vào kho phân xưởng theo ngày
    xuất sang ngang bên kho công ty đưa ra không" — chọn CÓ).

    KHÔNG sinh mã lô mới khi tách 1 phần (yêu cầu người dùng 2026-09-14: "1 lô tồn ở 2 kho số
    lượng khác nhau hoàn toàn bình thường") — nếu kho đích ĐÃ có sẵn 1 dòng cùng lot_code (từ lần
    điều chuyển trước), CỘNG DỒN vào đúng dòng đó thay vì tạo dòng thứ 3; chỉ khi kho đích CHƯA có
    dòng nào mới tách dòng mới, dùng LẠI cùng lot_code (mirror UniqueConstraint mới
    `uq_material_lot_year_code_location`, xem models/materials.py)."""
    lot = _lock_lot(db, lot_id)
    _assert_transfer_scope(user, lot.location, location_to)
    if lot.status == LotStatus.ON_HOLD.value:
        raise DomainError(f"Lô {lot.lot_code} đang HOLD (chờ khai báo/duyệt chỉ tiêu chất lượng), "
                          "không được chuyển kho.")
    if quantity <= 0 or quantity > lot.quantity + 1e-6:
        raise DomainError(f"Số lượng chuyển không hợp lệ (tồn {lot.quantity} {lot.uom}).")
    loc_from = lot.location
    sibling = db.execute(lock_for_update(select(MaterialLot).where(
        MaterialLot.lot_year == lot.lot_year, MaterialLot.lot_code == lot.lot_code,
        MaterialLot.location == location_to, MaterialLot.lot_id != lot.lot_id), MaterialLot)).scalar_one_or_none()
    edge = None
    if sibling is None and quantity >= lot.quantity - 1e-6:
        # Không có dòng anh em ở kho đích + chuyển hết tồn -> đổi vị trí NGUYÊN dòng, không tách.
        lot.location = location_to
        moved_lot = lot
    elif sibling is not None:
        # Kho đích ĐÃ có dòng cùng lot_code -> cộng dồn vào đó (dù chuyển 1 phần hay toàn bộ).
        lot.quantity = round(lot.quantity - quantity, 4)
        # So sánh bằng epsilon (mirror issue()) — trừ dần bằng float có thể để lại số dư cực nhỏ.
        if lot.quantity <= 1e-6:
            lot.quantity = 0.0
            lot.status = LotStatus.CONSUMED.value
        sibling.quantity = round(sibling.quantity + quantity, 4)
        if sibling.status == LotStatus.CONSUMED.value:
            sibling.status = LotStatus.AVAILABLE.value
        moved_lot = sibling
        edge = GenealogyEdge(edge_id=new_id(), from_type="lot", from_id=lot.lot_id, to_type="lot",
                             to_id=moved_lot.lot_id, relation=GenealogyRelation.SPLIT.value,
                             quantity=quantity, uom=lot.uom, source_event="transfer")
        db.add(edge)
    else:
        # Kho đích chưa có dòng nào + chuyển 1 phần -> tách dòng mới, DÙNG LẠI cùng lot_code.
        lot.quantity = round(lot.quantity - quantity, 4)
        moved_lot = MaterialLot(lot_id=new_id(), lot_code=lot.lot_code, lot_year=lot.lot_year,
                                material_id=lot.material_id, product_id=lot.product_id, lot_type=lot.lot_type,
                                supplier_lot=lot.supplier_lot, supplier_id=lot.supplier_id,
                                kcs_lot_no=lot.kcs_lot_no, unit_price=lot.unit_price,
                                quantity=quantity, uom=lot.uom, status=lot.status, expiry=lot.expiry,
                                location=location_to, created_at=lot.created_at)
        db.add(moved_lot)
        db.flush()
        edge = GenealogyEdge(edge_id=new_id(), from_type="lot", from_id=lot.lot_id, to_type="lot",
                             to_id=moved_lot.lot_id, relation=GenealogyRelation.SPLIT.value,
                             quantity=quantity, uom=lot.uom, source_event="transfer")
        db.add(edge)
    mv = _move(db, "transfer", moved_lot, quantity, user, ts=ts, location_from=loc_from, location_to=location_to,
              mode=mode, reason=reason, request_id=request_id, request_line_id=request_line_id,
              reversal_of=reversal_of)
    if edge is not None:
        # Flush để stock_movement (mv) THẬT SỰ tồn tại trong DB TRƯỚC khi gán genealogy_edge.movement_id
        # (FK → stock_movement). Model không có relationship() nên SQLAlchemy KHÔNG tự xếp INSERT mv
        # trước edge trong 1 flush chung → MSSQL enforce FK vỡ 547 (SQLite bỏ qua). Flush ở đây chèn
        # edge với movement_id=NULL (hợp lệ, nullable) + mv; gán bên dưới thành UPDATE khi mv đã có.
        db.flush()
        edge.movement_id = mv.movement_id
    record_audit(db, entity_type="lot", entity_id=moved_lot.lot_id, action="transfer", actor=user,
                 after={"from": loc_from, "to": location_to, "quantity": quantity,
                       "split_from": lot.lot_id if moved_lot is not lot else None})
    if commit:
        db.commit()
    else:
        db.flush()
    db.refresh(mv)
    return {"lot_id": moved_lot.lot_id, "location": moved_lot.location, "movement_id": mv.movement_id}


def _is_workshop_location(location: str) -> bool:
    return bool(location) and "phân xưởng" in location.lower()


def _warehouse_token(location: str) -> str:
    return "phan_xuong" if _is_workshop_location(location) else "cong_ty"


def _assert_location_scope(user: User, location: str) -> None:
    """Chặn thao tác 1-địa-điểm (nhập/xuất/hoàn/kiểm kê) ngoài phạm vi kho được phân
    (`User.scope_warehouse`: cong_ty|phan_xuong|"*") — vd Thủ kho công ty không được
    nhập/xuất trực tiếp tại Kho phân xưởng và ngược lại. `location` rỗng/None (kiểm kê
    không lọc theo kho cụ thể) không bị chặn, theo đúng quy ước các chiều scope khác
    (bản ghi chưa gắn phạm vi cụ thể thì không khoá cứng)."""
    if not location:
        return
    require_scope(user, "warehouse", _warehouse_token(location))


def _assert_transfer_scope(user: User, loc_from: str, loc_to: str) -> None:
    """Chuyển kho (transfer) luôn đụng tới 2 địa điểm — cho phép nếu user có phạm vi ở
    ÍT NHẤT 1 trong 2 đầu (nguồn hoặc đích): Thủ kho công ty duyệt đề nghị nhận kho di
    chuyển Kho công ty (đầu họ có quyền) → Kho phân xưởng vẫn hợp lệ; người phân xưởng
    điều chuyển ngược lại Kho phân xưởng (đầu họ có quyền) → Kho công ty cũng hợp lệ.
    Chỉ chặn khi user không có quyền ở CẢ HAI đầu (vd dùng tài khoản kho công ty để
    chuyển thẳng giữa 2 lô đều đang ở Kho phân xưởng)."""
    if has_scope(user, "warehouse", _warehouse_token(loc_from)) or \
       has_scope(user, "warehouse", _warehouse_token(loc_to)):
        return
    raise PermissionError_(
        f"Ngoài phạm vi kho được phân: tài khoản '{user.username}' không có quyền "
        f"chuyển kho giữa '{loc_from}' và '{loc_to}'."
    )


def stock_on_hand(db: Session, location: str = None) -> list[dict]:
    """Xem tồn kho theo vật tư (lọc theo kho nếu truyền `location`).

    `on_hand` (dùng để so `stock_min`/cảnh báo thiếu hụt) chỉ tính lô KHẢ DỤNG (available/
    released) — loại trừ lô đang HOLD (chờ khai báo/duyệt chỉ tiêu chất lượng) hoặc SCRAPPED
    (đã hỏng/trả NCC), vì 2 loại này không thể xuất/chuyển được (issue()/transfer() đều chặn)
    nên không nên tính là tồn "khả dụng" — trước đây gộp chung khiến số tồn hiển thị cao hơn
    thực tế dùng được.

    `pending_qc` = tổng SL đang ở lô HOLD (đã nhập kho vật lý nhưng chưa qua QC) và
    `actual_total` = on_hand + pending_qc — tổng SL thực tế đang nằm trong kho (kể cả lô chưa
    qua QC), phục vụ đối chiếu kiểm kê thực tế, tách biệt với con số "khả dụng để xuất/chuyển".

    SỬA 2026-09-15: trước đây lọc `location` bằng `_location_filter_clause` NGAY TRONG câu SQL
    (mệnh đề phủ định `~...contains(...)` cho "Kho công ty") — kiểm chứng thật trên SQL Server
    production phát hiện mệnh đề phủ định này KHÔNG lọc được gì (trả về y hệt không lọc), khiến
    "Tồn kho công ty" hiển thị TRÙNG với "Tồn kho phân xưởng" cho mọi vật tư (yêu cầu người dùng
    2026-09-15, phát hiện qua dòng "Gạo tẻ" ở gợi ý cấp liệu). Đổi sang lọc bằng PYTHON
    (`_asof_loc_matcher`, đã dùng ổn định ở _material_balances_as_of/lot_on_hand_as_of) thay vì
    dựa vào SQL — an toàn chắc chắn, không phụ thuộc cách SQL Server dịch mệnh đề phủ định."""
    stmt = select(MaterialLot.material_id, MaterialLot.status, MaterialLot.quantity,
                 MaterialLot.uom, MaterialLot.location).where(
        MaterialLot.material_id.isnot(None),
        MaterialLot.status.in_([LotStatus.AVAILABLE.value, LotStatus.RELEASED.value,
                                 LotStatus.ON_HOLD.value]))
    loc_matches = _asof_loc_matcher(location)
    rows = [r for r in db.execute(stmt).all() if loc_matches(r.location)]
    if not rows:
        return []
    agg = {}
    for material_id, status, total, uom, _loc in rows:
        a = agg.setdefault(material_id, {"uom": uom, "available": 0.0, "pending_qc": 0.0})
        if status == LotStatus.ON_HOLD.value:
            a["pending_qc"] += total or 0
        else:
            a["available"] += total or 0
    mats = {m.material_id: m for m in db.execute(
        select(Material).where(Material.material_id.in_(agg.keys()))).scalars().all()}
    out = []
    for material_id, a in agg.items():
        mat = mats.get(material_id)
        on_hand = round(a["available"], 4)
        pending_qc = round(a["pending_qc"], 4)
        stock_min = mat.stock_min if mat else None
        out.append({"material_id": material_id, "material_code": mat.code if mat else material_id,
                    "material_name": mat.name if mat else "", "on_hand": on_hand,
                    "actual_total": round(on_hand + pending_qc, 4), "pending_qc": pending_qc,
                    "uom": a["uom"], "category": mat.category if mat else None,
                    "stock_min": stock_min, "low_stock": stock_min is not None and on_hand < stock_min})
    return sorted(out, key=lambda x: x["material_code"])


def _asof_loc_matcher(location: str):
    def loc_matches(loc):
        if not location:
            return True
        if _is_workshop_location(location):
            return _is_workshop_location(loc or "")
        return not _is_workshop_location(loc or "")
    return loc_matches


def _nau_consume_as_of(db: Session, as_of) -> list[tuple["MaterialLot", float]]:
    """[(lô NVL, SL đã cấp)] cho MỌI lượt cấp liệu vào mẻ Nấu (GenealogyEdge relation=consume,
    to_type="batch") có "Ngày cấp" (mốc hiệu lực = `batch.start_at`, fallback `edge.event_time`
    nếu mẻ chưa khai start_at — dữ liệu cũ trước khi bắt buộc) <= `as_of`. Dùng chung cho
    _material_balances_as_of (trừ theo material_id) và _lot_balances_as_of (trừ theo lot_id) —
    xem lý do ở docstring _material_balances_as_of."""
    # `as_of` có thể đến từ query param HTTP naive (không kèm offset) trong khi effective (start_
    # at/event_time, cột UTCDateTime()) luôn aware -> so sánh raise TypeError thẳng (mirror lỗi
    # thực tế đã gặp ở _consumed_lot_edges, cùng nguyên nhân) — chuẩn hoá về aware trước khi so.
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=utcnow().tzinfo)
    edges = db.execute(select(GenealogyEdge).where(
        GenealogyEdge.to_type == "batch", GenealogyEdge.from_type == "lot",
        GenealogyEdge.relation == GenealogyRelation.CONSUME.value)).scalars().all()
    if not edges:
        return []
    # batch_ids/lot_ids TÍCH LŨY THEO THỜI GIAN (mọi lượt cấp liệu vào mẻ Nấu từng ghi nhận,
    # không lọc ngày) — chia mẻ tránh vỡ trần 2100 tham số bind của SQL Server khi phình to
    # (mirror common.py::execute_in_chunks, xem memory item 18/DEPLOY-CONTRACT §2(H)).
    batch_ids = list({e.to_id for e in edges})
    start_at_by_batch = dict(execute_in_chunks(db, lambda chunk: select(
        BatchExecution.batch_id, BatchExecution.start_at).where(
        BatchExecution.batch_id.in_(chunk)), batch_ids))
    lots = {l.lot_id: l for l in execute_in_chunks(db, lambda chunk: select(MaterialLot).where(
        MaterialLot.lot_id.in_(chunk)), {e.from_id for e in edges}, scalars=True)}
    out = []
    for e in edges:
        if not e.quantity:
            continue
        lot = lots.get(e.from_id)
        if not lot:
            continue
        effective = start_at_by_batch.get(e.to_id) or e.event_time
        if effective <= as_of:
            out.append((lot, e.quantity))
    return out


def _material_balances_as_of(db: Session, as_of, location: str = None) -> dict[str, float]:
    """{material_id: số dư dựng lại từ lịch sử StockMovement tính đến hết thời điểm `as_of`} —
    khác stock_on_hand() vốn đọc thẳng MaterialLot.quantity (số dư TRỰC TIẾP hiện tại, không lùi
    được quá khứ). Tính TRỰC TIẾP theo material_id (KHÔNG qua lot_id trước rồi mới gộp) — vì
    transfer() khi TÁCH lô (`_transfer_lot`, quantity < tồn lô gốc) chỉ ghi StockMovement gắn với
    LÔ MỚI, lô GỐC không có dòng riêng cho phần đã giảm; nếu gộp qua lot_id rồi mới cộng theo
    material sẽ bị sai (lô gốc "thấy" như chưa hề giảm). Ở cấp material_id thì không sao vì
    location_from/location_to đã có sẵn ngay trên mỗi dòng, không cần biết lô nào.

    Diễn giải dấu mỗi loại giao dịch:
    - receipt/return: LUÔN +quantity; chỉ tính nếu location_to khớp bộ lọc (hoặc không lọc).
    - issue: LUÔN -quantity; chỉ tính nếu location_from khớp bộ lọc.
    - transfer: không đổi TỔNG công ty (chỉ đổi vị trí) — lọc "Tất cả" thì BỎ QUA hẳn (net 0);
      lọc theo 1 kho cụ thể thì +quantity nếu location_to khớp, -quantity nếu location_from khớp.
    - adjust (từ Kiểm kê định kỳ): location_to-only = TĂNG (+quantity), location_from-only =
      GIẢM (-quantity) — xem _adjust_loc_kwargs (chỉ 1 trong 2 field được set từ 2026-10-11). Dữ
      liệu CŨ (cả 2 field cùng set, trước fix) vẫn BỎ QUA như trước (không xác định được dấu) —
      vật tư có kiểm kê điều chỉnh TRƯỚC 2026-10-11 có thể lệch nhẹ nếu tra as-of trước ngày lọc.

    Cấp liệu vào mẻ Nấu (GenealogyEdge relation=consume, to_type="batch") KHÔNG tạo StockMovement
    riêng (xem services/dispense.py::consume_lot) nên trước đây hoàn toàn KHÔNG bị trừ ở đây —
    "Tồn kho phân xưởng tính đến ngày X" không phản ánh NVL đã cấp cho mẻ Nấu (yêu cầu người dùng
    2026-09-15: "khi xem tồn kho phân xưởng thì phải tính tồn trừ đi lượng đã xuất, tức là ngày
    cấp liệu"). Mốc trừ dùng `batch.start_at` ("Ngày cấp" — ngày mẻ THỰC SỰ bắt đầu nấu, có thể
    khai lùi ngày, KHÁC `event_time` là giờ bấm nút thật) — coi như NVL đã "rời khỏi" Kho phân
    xưởng kể từ đúng thời điểm mẻ bắt đầu, không phải lúc dữ liệu được nhập vào hệ thống. Lọc/Chiết
    (BatchFilterLotMaterialUsage/BatchPackLotMaterialUsage) KHÔNG cần xử lý riêng — cả 2 đều gọi
    thẳng warehouse_svc.issue() (tạo StockMovement thật, xem services/batch_pipeline.py::
    add_filter_lot_material/add_pack_lot_material) nên đã được tính đúng qua nhánh "issue" ở trên."""
    stmt = select(StockMovement.material_id, StockMovement.movement_type, StockMovement.quantity,
                 StockMovement.location_from, StockMovement.location_to).where(
        StockMovement.ts <= as_of, StockMovement.material_id.isnot(None))
    rows = db.execute(stmt).all()
    loc_matches = _asof_loc_matcher(location)
    out: dict[str, float] = {}
    for material_id, mtype, qty, loc_from, loc_to in rows:
        delta = 0.0
        if mtype in ("receipt", "return"):
            if loc_matches(loc_to):
                delta = qty
        elif mtype == "issue":
            if loc_matches(loc_from):
                delta = -qty
        elif mtype == "transfer" and location:
            if loc_matches(loc_to):
                delta += qty
            if loc_matches(loc_from):
                delta -= qty
        elif mtype == "adjust":
            if loc_to and not loc_from:
                if loc_matches(loc_to):
                    delta = qty
            elif loc_from and not loc_to:
                if loc_matches(loc_from):
                    delta = -qty
            # else: cả 2 field cùng set (dữ liệu cũ) hoặc đều rỗng -> không xác định, bỏ qua.
        if delta:
            out[material_id] = out.get(material_id, 0.0) + delta
    # Bù cho lô KHÔNG có StockMovement nào (VD dữ liệu nạp thẳng vào DB từ hệ thống cũ, không qua
    # receive()/issue() của app nên chưa từng ghi giao dịch) — không có lịch sử để dựng lại, nên
    # lấy tạm MaterialLot.quantity/created_at HIỆN TẠI làm mốc duy nhất đã biết: coi như lô này
    # "có mặt" nguyên vẹn kể từ created_at, tính vào mọi as_of >= created_at.
    # SELECT DISTINCT bản thân nó an toàn (không có .in_()) — nhưng ~col.in_(moved_lot_ids) ngay
    # dưới đây sinh 1 tham số bind/phần tử, cùng rủi ro trần 2100 của SQL Server khi bảng
    # StockMovement đã tích lũy nhiều lô (đúng họ bảng gây sự cố Kho TP 4737 pallet, 2026-10) —
    # thay NOT IN(list) bằng NOT IN(subquery), SQL Server đánh giá phía server, không sinh tham
    # số nào dù bảng lớn tới đâu (mirror memory item 18/DEPLOY-CONTRACT §2(H)).
    moved_lot_ids_subq = select(StockMovement.lot_id).where(StockMovement.lot_id.isnot(None)).distinct()
    moved_lot_ids = {r[0] for r in db.execute(moved_lot_ids_subq)}
    if loc_matches("Kho phân xưởng"):
        # CHỈ trừ cho lô đã có StockMovement thật (moved_lot_ids) — lô "mồ côi" dùng thẳng
        # MaterialLot.quantity HIỆN TẠI bên dưới, đã tự nhiên trừ sẵn phần cấp Nấu rồi (tránh trừ
        # trùng 2 lần — xem giải thích tương tự ở _lot_balances_as_of).
        for lot, qty in _nau_consume_as_of(db, as_of):
            if lot.material_id and lot.lot_id in moved_lot_ids:
                out[lot.material_id] = out.get(lot.material_id, 0.0) - qty
    orphan_lots = db.execute(select(MaterialLot).where(
        MaterialLot.lot_type == "material", MaterialLot.created_at <= as_of,
        MaterialLot.lot_id.not_in(moved_lot_ids_subq))).scalars().all()
    for lot in orphan_lots:
        if lot.material_id and loc_matches(lot.location) and lot.quantity:
            out[lot.material_id] = out.get(lot.material_id, 0.0) + lot.quantity
    return out


def stock_on_hand_as_of(db: Session, as_of, location: str = None) -> list[dict]:
    """Tồn kho THEO VẬT TƯ tính đến hết 1 ngày trong quá khứ — xem giới hạn đã biết (adjust) và
    diễn giải dấu ở _material_balances_as_of(). Chỉ trả về 1 con số "on_hand" duy nhất — KHÔNG
    tách được available/pending_qc như stock_on_hand() vì trạng thái lô (on_hold/released...) là
    giá trị SỐNG, không có lịch sử để dựng lại."""
    agg = {mid: q for mid, q in _material_balances_as_of(db, as_of, location).items() if q > 1e-6}
    if not agg:
        return []
    mats = {m.material_id: m for m in db.execute(
        select(Material).where(Material.material_id.in_(agg.keys()))).scalars().all()}
    out = [{"material_id": mid, "material_code": mats[mid].code if mid in mats else mid,
           "material_name": mats[mid].name if mid in mats else "",
           "category": mats[mid].category if mid in mats else None,
           "uom": mats[mid].uom if mid in mats else "", "on_hand": round(total, 4)}
          for mid, total in agg.items()]
    return sorted(out, key=lambda x: x["material_code"])


def _lot_balances_as_of(db: Session, as_of) -> tuple[dict[str, float], dict[str, str]]:
    """({lot_id: số dư}, {lot_id: vị trí ước tính}) dựng lại từ lịch sử StockMovement tính đến hết
    `as_of` — dùng riêng cho tồn THEO LÔ (lot_on_hand_as_of). Tính KHÔNG phụ thuộc bộ lọc kho (bộ
    lọc chỉ áp dụng SAU, ở lot_on_hand_as_of) — vì số dư/vị trí LỊCH SỬ thật của 1 lô là cố định,
    không phụ thuộc đang xem theo kho nào.

    Vị trí ước tính = location_to (hoặc giữ nguyên nếu issue, vì issue không đổi vị trí) của giao
    dịch GẦN NHẤT ảnh hưởng tới lô — xử lý các dòng theo thứ tự `ts` TĂNG DẦN (kèm `created_at`
    làm tiêu chí phụ khi `ts` trùng nhau — VD approve_sang_ngang giờ gán transfer.ts = đúng ts
    của receipt gốc, xem _transfer_lot — SQL không đảm bảo thứ tự giữa các dòng cùng `ts`, phải
    tự chốt bằng `created_at` LUÔN là thời điểm ghi thật, phản ánh đúng thứ tự nghiệp vụ thật dù
    `ts` trùng) nên giá trị ghi sau cùng luôn là mới nhất trong khoảng tính đến `as_of`.

    Bù trừ phần bị THIẾU do transfer() TÁCH/GỘP lô (`_transfer_lot`) — StockMovement "transfer"
    chỉ gắn với LÔ ĐÍCH (moved_lot: lô mới tách HOẶC dòng anh em đã có sẵn được gộp thêm vào), lô
    NGUỒN không có dòng StockMovement riêng ghi nhận phần đã giảm. Dùng GenealogyEdge(relation=
    "split", source_event="transfer").movement_id — gắn ĐÚNG 1-1 với StockMovement đã sinh ra nó
    (xem models/materials.py, migration ae7424b8e601) — để biết chính xác lô NGUỒN của TỪNG lượt
    transfer, thay vì suy luận qua "lần đầu thấy lot_id trong lịch sử" (không còn đúng từ khi 1
    lô có thể được gộp LẶP LẠI nhiều lần vào CÙNG 1 dòng đích — dòng đích khi đó đã có số dư từ
    trước, "lần đầu thấy" sẽ sai cho lượt gộp thứ 2 trở đi). KHÔNG có cạnh (transfer đổi vị trí
    NGUYÊN 1 dòng, không tách/gộp) → không đổi số dư, chỉ đổi vị trí (bug đã phát hiện 2026-09-09,
    audit approve_sang_ngang: lô chuyển nguyên vẹn 70kg bị cộng dồn nhầm thành 140kg).

    adjust (từ Kiểm kê định kỳ): location_to-only = TĂNG, location_from-only = GIẢM (xem
    _adjust_loc_kwargs, chỉ 1 trong 2 field được set từ 2026-10-11) — không đổi vị trí lô (kiểm
    kê không chuyển kho) nên KHÔNG cập nhật `locations`. Dữ liệu CŨ (cả 2 field cùng set, trước
    fix) vẫn BỎ QUA như trước (không xác định được dấu).

    Cấp liệu vào mẻ Nấu (GenealogyEdge relation=consume) trừ riêng qua _nau_consume_as_of, dùng
    `batch.start_at` ("Ngày cấp") làm mốc hiệu lực — xem lý do ở _material_balances_as_of."""
    origin_by_movement = dict(db.execute(select(GenealogyEdge.movement_id, GenealogyEdge.from_id).where(
        GenealogyEdge.from_type == "lot", GenealogyEdge.to_type == "lot",
        GenealogyEdge.relation == GenealogyRelation.SPLIT.value,
        GenealogyEdge.source_event == "transfer",
        GenealogyEdge.movement_id.isnot(None))).all())
    stmt = select(StockMovement.movement_id, StockMovement.lot_id, StockMovement.movement_type,
                 StockMovement.quantity, StockMovement.location_from, StockMovement.location_to).where(
        StockMovement.ts <= as_of, StockMovement.lot_id.isnot(None)
    ).order_by(StockMovement.ts.asc(), StockMovement.created_at.asc())
    rows = db.execute(stmt).all()
    balances: dict[str, float] = {}
    locations: dict[str, str] = {}
    for movement_id, lot_id, mtype, qty, loc_from, loc_to in rows:
        if mtype in ("receipt", "return"):
            balances[lot_id] = balances.get(lot_id, 0.0) + qty
            if loc_to:
                locations[lot_id] = loc_to
        elif mtype == "issue":
            balances[lot_id] = balances.get(lot_id, 0.0) - qty
        elif mtype == "transfer":
            origin_id = origin_by_movement.get(movement_id)
            if origin_id:
                # Lượt transfer này tách dòng mới HOẶC gộp thêm vào dòng đích đã có -> cộng đúng
                # phần vừa nhận cho lot_id (đích), trừ đúng phần đã mất cho origin_id (nguồn).
                balances[lot_id] = balances.get(lot_id, 0.0) + qty
                balances[origin_id] = balances.get(origin_id, 0.0) - qty
            # else: đổi vị trí NGUYÊN 1 dòng, không tách/gộp -> không đổi số dư.
            if loc_to:
                locations[lot_id] = loc_to
        elif mtype == "adjust":
            if loc_to and not loc_from:
                balances[lot_id] = balances.get(lot_id, 0.0) + qty
            elif loc_from and not loc_to:
                balances[lot_id] = balances.get(lot_id, 0.0) - qty
            # else: cả 2 field cùng set (dữ liệu cũ) hoặc đều rỗng -> không xác định, bỏ qua.
    # Bù cho lô KHÔNG có StockMovement nào (VD dữ liệu nạp thẳng vào DB từ hệ thống cũ) — lấy tạm
    # MaterialLot.quantity/location/created_at HIỆN TẠI làm mốc duy nhất đã biết (mirror
    # _material_balances_as_of, xem giải thích ở đó).
    # NOT IN(subquery) thay vì NOT IN(list) — tránh vỡ trần 2100 tham số bind của SQL Server khi
    # StockMovement đã tích lũy nhiều lô (mirror _material_balances_as_of ngay trên, xem memory
    # item 18/DEPLOY-CONTRACT §2(H)).
    moved_lot_ids_subq = select(StockMovement.lot_id).where(StockMovement.lot_id.isnot(None)).distinct()
    moved_lot_ids = {r[0] for r in db.execute(moved_lot_ids_subq)}
    # Trừ cấp liệu Nấu CHỈ cho lô đã có StockMovement thật (moved_lot_ids) — lô "mồ côi" (không
    # StockMovement nào) dùng thẳng MaterialLot.quantity HIỆN TẠI làm mốc duy nhất đã biết (bên
    # dưới), số đó ĐÃ tự nhiên trừ sẵn phần đã cấp Nấu rồi — trừ thêm ở đây sẽ bị trừ TRÙNG 2 lần.
    for lot, qty in _nau_consume_as_of(db, as_of):
        if lot.lot_id in moved_lot_ids:
            balances[lot.lot_id] = balances.get(lot.lot_id, 0.0) - qty
    orphan_lots = db.execute(select(MaterialLot).where(
        MaterialLot.lot_type == "material", MaterialLot.created_at <= as_of,
        MaterialLot.lot_id.not_in(moved_lot_ids_subq))).scalars().all()
    for lot in orphan_lots:
        if lot.quantity:
            balances[lot.lot_id] = balances.get(lot.lot_id, 0.0) + lot.quantity
            if lot.location:
                locations[lot.lot_id] = lot.location
    return balances, locations


def _as_aware(dt):
    """Chuẩn hoá datetime naive -> aware (coi naive = UTC, mirror cách _nau_consume_as_of xử lý
    as_of) — dùng làm khoá dict thống nhất giữa các as_of truyền vào từ nhiều nguồn khác nhau
    (query param HTTP naive vs cột UTCDateTime() aware)."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=utcnow().tzinfo)


def _compute_lot_balances(movement_rows, origin_by_movement, nau_entries, orphan_lots,
                          moved_lot_ids_alltime) -> tuple[dict[str, float], dict[str, str]]:
    """Phần TÍNH TOÁN thuần (không truy vấn DB) của _lot_balances_as_of — mirror Y HỆT logic của
    hàm đó (cùng cách diễn giải dấu từng loại giao dịch), tách riêng để dùng lại được cho
    `_lot_balances_as_of_bulk` (tính NHIỀU mốc as_of từ 1 lần tải dữ liệu, xem hàm đó) mà không
    phải lặp lại/diễn giải lại logic — tránh lệch nhau giữa 2 nơi (rủi ro thực tế: tự tay suy diễn
    lại logic dễ sai, xem audit hiệu năng 2026-12-02).

    `movement_rows`: StockMovement ĐÃ LỌC SẴN theo đúng 1 mốc as_of (ts <= as_of), sắp theo
    ts/created_at tăng dần. `nau_entries`: [(lô, SL)] cấp liệu Nấu ĐÃ LỌC SẴN theo as_of đó.
    `orphan_lots`: MaterialLot KHÔNG có StockMovement nào (bất kể thời điểm) ĐÃ LỌC SẴN theo
    created_at <= as_of đó. `moved_lot_ids_alltime`: set lot_id CÓ StockMovement, tính trên TOÀN
    BỘ lịch sử (không giới hạn as_of) — mirror đúng `moved_lot_ids` gốc."""
    balances: dict[str, float] = {}
    locations: dict[str, str] = {}
    for r in movement_rows:
        movement_id, lot_id, mtype, qty, loc_from, loc_to = (
            r.movement_id, r.lot_id, r.movement_type, r.quantity, r.location_from, r.location_to)
        if mtype in ("receipt", "return"):
            balances[lot_id] = balances.get(lot_id, 0.0) + qty
            if loc_to:
                locations[lot_id] = loc_to
        elif mtype == "issue":
            balances[lot_id] = balances.get(lot_id, 0.0) - qty
        elif mtype == "transfer":
            origin_id = origin_by_movement.get(movement_id)
            if origin_id:
                balances[lot_id] = balances.get(lot_id, 0.0) + qty
                balances[origin_id] = balances.get(origin_id, 0.0) - qty
            if loc_to:
                locations[lot_id] = loc_to
        elif mtype == "adjust":
            if loc_to and not loc_from:
                balances[lot_id] = balances.get(lot_id, 0.0) + qty
            elif loc_from and not loc_to:
                balances[lot_id] = balances.get(lot_id, 0.0) - qty
    for lot, qty in nau_entries:
        if lot.lot_id in moved_lot_ids_alltime:
            balances[lot.lot_id] = balances.get(lot.lot_id, 0.0) - qty
    for lot in orphan_lots:
        if lot.quantity:
            balances[lot.lot_id] = balances.get(lot.lot_id, 0.0) + lot.quantity
            if lot.location:
                locations[lot.lot_id] = lot.location
    return balances, locations


def _nau_consume_as_of_bulk(db: Session, material_ids, max_as_of) -> list[tuple["MaterialLot", float, object]]:
    """Mirror `_nau_consume_as_of` nhưng (1) CHỈ xét lô thuộc `material_ids` (2) trả kèm "ngày
    hiệu lực" của từng lượt cấp liệu thay vì tự lọc theo 1 as_of duy nhất — để
    `_lot_balances_as_of_bulk` tự cắt theo TỪNG mốc as_of khác nhau trên CÙNG 1 lần tải này."""
    if not material_ids:
        return []
    max_as_of = _as_aware(max_as_of)
    lot_ids = {r[0] for r in execute_in_chunks(db, lambda chunk: select(MaterialLot.lot_id).where(
        MaterialLot.material_id.in_(chunk)), list(material_ids))}
    if not lot_ids:
        return []
    edges = execute_in_chunks(db, lambda chunk: select(GenealogyEdge).where(
        GenealogyEdge.to_type == "batch", GenealogyEdge.from_type == "lot",
        GenealogyEdge.relation == GenealogyRelation.CONSUME.value,
        GenealogyEdge.from_id.in_(chunk)), list(lot_ids), scalars=True)
    if not edges:
        return []
    batch_ids = list({e.to_id for e in edges})
    start_at_by_batch = dict(execute_in_chunks(db, lambda chunk: select(
        BatchExecution.batch_id, BatchExecution.start_at).where(
        BatchExecution.batch_id.in_(chunk)), batch_ids))
    lots = {l.lot_id: l for l in execute_in_chunks(db, lambda chunk: select(MaterialLot).where(
        MaterialLot.lot_id.in_(chunk)), list({e.from_id for e in edges}), scalars=True)}
    out = []
    for e in edges:
        if not e.quantity:
            continue
        lot = lots.get(e.from_id)
        if not lot:
            continue
        effective = start_at_by_batch.get(e.to_id) or e.event_time
        if _as_aware(effective) <= max_as_of:
            out.append((lot, e.quantity, _as_aware(effective)))
    return out


def _lot_balances_as_of_bulk(db: Session, material_ids, as_of_dates: list) -> dict:
    """{as_of (đúng giá trị đã truyền trong `as_of_dates`): (balances, locations)} — mirror
    `_lot_balances_as_of` nhưng (1) CHỈ quét lịch sử của `material_ids` (không phải toàn nhà máy)
    (2) tính cho NHIỀU `as_of_dates` từ 1 LẦN TẢI DỮ LIỆU duy nhất, thay vì gọi lại DB cho mỗi mốc
    — dùng khi cần tồn-theo-ngày cho NHIỀU mốc khác nhau cùng lúc (VD mỗi phiếu "Xuất theo đề
    nghị" có 1 "Ngày đề nghị nhận kho" riêng, gần như không phiếu nào trùng ngày) (audit hiệu năng
    2026-12-02: GET /warehouse/requests mất 26s/175 phiếu + FE gọi 29 lần /stock/as-of/lots riêng
    — cả 2 đều do gọi lặp lại hàm full-company-scan cho từng mốc).

    CHỈ DÙNG ĐỂ HIỂN THỊ (cột "Tồn tại ngày đề nghị", dropdown chọn lô) — KHÔNG dùng cho các chỗ
    CHẶN nghiệp vụ (fulfill_request_line/fulfill_all_lines/create_request/update_request...),
    những nơi đó vẫn giữ nguyên `_lot_balances_as_of`/`lot_on_hand_as_of` gốc (đã kiểm chứng ổn
    định lâu nay, không đổi hành vi nghiệp vụ đã chạy đúng) — tách bulk riêng để giảm rủi ro ảnh
    hưởng các quyết định chặn/cho xuất đang hoạt động đúng."""
    material_ids = set(material_ids)
    norm_dates = [_as_aware(d) for d in as_of_dates]
    distinct_dates = sorted(set(norm_dates))
    if not distinct_dates or not material_ids:
        return dict(zip(as_of_dates, [({}, {})] * len(as_of_dates)))
    max_as_of = distinct_dates[-1]
    origin_by_movement = dict(db.execute(select(GenealogyEdge.movement_id, GenealogyEdge.from_id).where(
        GenealogyEdge.from_type == "lot", GenealogyEdge.to_type == "lot",
        GenealogyEdge.relation == GenealogyRelation.SPLIT.value,
        GenealogyEdge.source_event == "transfer",
        GenealogyEdge.movement_id.isnot(None))).all())
    all_rows = execute_in_chunks(db, lambda chunk: select(StockMovement).where(
        StockMovement.material_id.in_(chunk), StockMovement.ts <= max_as_of,
        StockMovement.lot_id.isnot(None)
    ).order_by(StockMovement.ts.asc(), StockMovement.created_at.asc()), list(material_ids), scalars=True)
    all_rows.sort(key=lambda r: (r.ts, r.created_at))
    moved_lot_ids_alltime = {r[0] for r in execute_in_chunks(db, lambda chunk: select(
        StockMovement.lot_id).where(StockMovement.material_id.in_(chunk),
                                    StockMovement.lot_id.isnot(None)).distinct(), list(material_ids))}
    all_nau = _nau_consume_as_of_bulk(db, material_ids, max_as_of)
    all_nau.sort(key=lambda t: t[2])
    all_lots_for_materials = execute_in_chunks(db, lambda chunk: select(MaterialLot).where(
        MaterialLot.material_id.in_(chunk), MaterialLot.lot_type == "material"),
        list(material_ids), scalars=True)
    all_orphans = [l for l in all_lots_for_materials if l.lot_id not in moved_lot_ids_alltime]
    all_orphans.sort(key=lambda l: l.created_at)

    result_by_norm: dict = {}
    for d in distinct_dates:
        movement_rows_d = [r for r in all_rows if r.ts <= d]
        nau_entries_d = [(lot, qty) for lot, qty, eff in all_nau if eff <= d]
        orphan_lots_d = [l for l in all_orphans if _as_aware(l.created_at) <= d]
        result_by_norm[d] = _compute_lot_balances(
            movement_rows_d, origin_by_movement, nau_entries_d, orphan_lots_d, moved_lot_ids_alltime)
    return {orig: result_by_norm[norm] for orig, norm in zip(as_of_dates, norm_dates)}


def lot_on_hand_as_of_bulk(db: Session, material_ids, as_of_dates: list, location: str = None) -> dict:
    """{as_of: [...lô...]} — mirror `lot_on_hand_as_of` nhưng cho NHIỀU `as_of_dates` + CHỈ quét
    lịch sử của `material_ids`, dùng `_lot_balances_as_of_bulk` (xem cảnh báo phạm vi ở đó: CHỈ
    DÙNG ĐỂ HIỂN THỊ)."""
    balances_by_date = _lot_balances_as_of_bulk(db, material_ids, as_of_dates)
    loc_matches = _asof_loc_matcher(location)
    all_lot_ids: set = set()
    for balances, _locs in balances_by_date.values():
        all_lot_ids.update(lid for lid, q in balances.items() if q > 1e-6)
    lots = {l.lot_id: l for l in execute_in_chunks(db, lambda chunk: select(MaterialLot).where(
        MaterialLot.lot_id.in_(chunk)), list(all_lot_ids), scalars=True)} if all_lot_ids else {}
    mat_ids = {l.material_id for l in lots.values() if l.material_id}
    mats = {m.material_id: m for m in db.execute(
        select(Material).where(Material.material_id.in_(mat_ids))).scalars().all()} if mat_ids else {}
    out_by_date = {}
    for as_of, (balances, locations) in balances_by_date.items():
        lot_ids = [lid for lid, q in balances.items() if q > 1e-6 and loc_matches(locations.get(lid))]
        out = []
        for lot_id in lot_ids:
            lot = lots.get(lot_id)
            if not lot:
                continue
            mat = mats.get(lot.material_id)
            out.append({"lot_id": lot.lot_id, "lot_code": lot.lot_code, "material_id": lot.material_id,
                        "material_code": mat.code if mat else lot.material_id, "material_name": mat.name if mat else "",
                        "quantity": round(balances[lot_id], 4), "uom": lot.uom, "created_at": lot.created_at,
                        "location": locations.get(lot_id) or lot.location})
        out_by_date[as_of] = sorted(out, key=lambda x: (x["material_code"] or "", x["lot_code"] or ""))
    return out_by_date


def _stock_at_company_as_of_bulk(db: Session, pairs: list[tuple[str, object]]) -> dict:
    """{(material_id, as_of): tổng tồn Kho công ty tính đến as_of} cho DANH SÁCH (material_id,
    as_of) cần — dùng cho cột "Tồn kho công ty tại ngày đề nghị" ở list_requests, 1 lần quét dữ
    liệu (scoped theo material_ids xuất hiện trong `pairs`) thay vì gọi `_stock_at_company_as_of`
    riêng cho TỪNG dòng/phiếu (audit hiệu năng 2026-12-02: GET /warehouse/requests mất 26s/175
    phiếu vì gần như phiếu nào cũng có "Ngày đề nghị nhận kho" khác nhau, cache theo as_of trùng
    hệt gần như vô dụng)."""
    if not pairs:
        return {}
    material_ids = {p[0] for p in pairs}
    as_of_dates = [p[1] for p in pairs]
    balances_by_date = _lot_balances_as_of_bulk(db, material_ids, as_of_dates)
    all_lot_ids: set = set()
    for balances, _locs in balances_by_date.values():
        all_lot_ids.update(balances.keys())
    lot_material = {}
    if all_lot_ids:
        rows = execute_in_chunks(db, lambda chunk: select(MaterialLot.lot_id, MaterialLot.material_id).where(
            MaterialLot.lot_id.in_(chunk)), list(all_lot_ids))
        lot_material = dict(rows)
    loc_matches = _asof_loc_matcher("Kho công ty")
    out = {}
    for mat_id, as_of in pairs:
        balances, locations = balances_by_date.get(as_of, ({}, {}))
        # q > 1e-6: mirror lot_on_hand_as_of (chỉ tính lô còn dư dương) — _stock_at_company_as_of
        # gốc luôn CỘNG DỒN qua lot_on_hand_as_of (đã tự lọc sẵn điều kiện này), không sum thẳng
        # balances thô.
        total = sum(q for lid, q in balances.items()
                   if q > 1e-6 and lot_material.get(lid) == mat_id and loc_matches(locations.get(lid)))
        out[(mat_id, as_of)] = round(total, 4)
    return out


def lot_on_hand_as_of(db: Session, as_of, location: str = None) -> list[dict]:
    """Tồn theo LÔ tính đến hết 1 ngày trong quá khứ — dùng cho Kho phân xưởng "Xem tồn kho"
    (liệt kê từng lô). Chỉ trả lô có số dư dựng lại > 0 (coi như "đã tồn tại" ở thời điểm đó),
    lọc theo VỊ TRÍ ƯỚC TÍNH tại thời điểm đó (xem _lot_balances_as_of) nếu có truyền `location`."""
    balances, locations = _lot_balances_as_of(db, as_of)
    loc_matches = _asof_loc_matcher(location)
    lot_ids = [lid for lid, q in balances.items() if q > 1e-6 and loc_matches(locations.get(lid))]
    if not lot_ids:
        return []
    # lot_ids = mọi lô còn dư tính đến ngày, tích lũy theo thời gian — chia mẻ tránh vỡ trần 2100
    # tham số bind của SQL Server (mirror common.py::execute_in_chunks, memory item 18).
    lots = {l.lot_id: l for l in execute_in_chunks(db, lambda chunk: select(MaterialLot).where(
        MaterialLot.lot_id.in_(chunk)), lot_ids, scalars=True)}
    mat_ids = {l.material_id for l in lots.values() if l.material_id}
    mats = {m.material_id: m for m in db.execute(
        select(Material).where(Material.material_id.in_(mat_ids))).scalars().all()} if mat_ids else {}
    out = []
    for lot_id in lot_ids:
        lot = lots.get(lot_id)
        if not lot:
            continue
        mat = mats.get(lot.material_id)
        out.append({"lot_id": lot.lot_id, "lot_code": lot.lot_code, "material_id": lot.material_id,
                    "material_code": mat.code if mat else lot.material_id, "material_name": mat.name if mat else "",
                    "quantity": round(balances[lot_id], 4), "uom": lot.uom, "created_at": lot.created_at,
                    "location": locations.get(lot_id) or lot.location})
    return sorted(out, key=lambda x: (x["material_code"] or "", x["lot_code"] or ""))


def low_stock_report(db: Session) -> list[dict]:
    """Chỉ các vật tư đang dưới ngưỡng tồn tối thiểu (Material.stock_min) — dùng cho biểu đồ
    "Tồn tối thiểu" ở Kho NVL, sắp theo mức thiếu hụt (deficit = stock_min - on_hand) giảm dần
    để vật tư cần xử lý gấp nhất hiện lên đầu."""
    rows = [r for r in stock_on_hand(db) if r["low_stock"]]
    for r in rows:
        r["deficit"] = round(r["stock_min"] - r["on_hand"], 4)
    return sorted(rows, key=lambda r: r["deficit"], reverse=True)


def last_receipt_defaults(db: Session, material_id: str) -> dict:
    """Gợi ý mặc định cho màn "Nhập kho" (Nhà CC + Vị trí cất) khi chọn 1 nguyên liệu — lấy từ
    lượt Nhập kho GẦN NHẤT của cùng vật tư này vào Kho công ty (sắp theo `created_at` — thời
    điểm bấm nút thật, KHÔNG dùng `ts` vì có thể bị khai lùi ngày, xem receive()) — yêu cầu
    người dùng 2026-09-19: "Nhà cung cấp cho gợi nhà cung cấp nhập cho vật tư đó lần gần nhất"
    (mirror luôn cho Vị trí cất, cùng logic)."""
    moves = db.execute(select(StockMovement).where(
        StockMovement.material_id == material_id, StockMovement.movement_type == "receipt",
    ).order_by(StockMovement.created_at.desc()).limit(20)).scalars().all()
    for mv in moves:
        if mv.lot_id and not _is_workshop_location(mv.location_to or ""):
            lot = db.get(MaterialLot, mv.lot_id)
            if lot:
                return {"supplier_id": lot.supplier_id, "location_id": lot.location_id}
    return {"supplier_id": None, "location_id": None}


def material_fifo_detail(db: Session, material_id: str) -> dict:
    """Chi tiết tồn theo lô của 1 vật tư, sắp FIFO (created_at tăng dần), tách theo kho —
    dùng để hiển thị cho người lập Lệnh lọc biết có đủ tồn theo đúng thứ tự lô cũ nhất
    hay không (khác stock_on_hand chỉ trả tổng, không có chi tiết từng lô)."""
    lots = db.execute(select(MaterialLot).where(
        MaterialLot.material_id == material_id, MaterialLot.quantity > 0,
        MaterialLot.status.in_([LotStatus.AVAILABLE.value, LotStatus.RELEASED.value]),
    )).scalars().all()
    lots_sorted = sorted(lots, key=lambda l: l.created_at)
    company = sum(l.quantity for l in lots_sorted if not _is_workshop_location(l.location or ""))
    workshop = sum(l.quantity for l in lots_sorted if _is_workshop_location(l.location or ""))
    return {
        "material_id": material_id,
        "stock_company": round(company, 4), "stock_workshop": round(workshop, 4),
        "stock_total": round(company + workshop, 4),
        "lots": [{"lot_id": l.lot_id, "lot_code": l.lot_code, "location": l.location,
                 "quantity": round(l.quantity, 4), "uom": l.uom, "received_at": l.created_at}
                for l in lots_sorted],
    }


def stock_card(db: Session, material_id: str = None, lot_id: str = None) -> list[dict]:
    """Thẻ kho: ledger có số dư luỹ kế. "adjust" (Kiểm kê định kỳ): dấu suy từ location_from/
    location_to (xem _adjust_loc_kwargs, chỉ 1 trong 2 field được set từ 2026-10-11) — dữ liệu
    CŨ (cả 2 field cùng set) coi là KHÔNG XÁC ĐỊNH, giữ sign=0 y hệt hành vi trước đây (không
    hồi tố/suy diễn sai cho dữ liệu lịch sử)."""
    stmt = select(StockMovement)
    if lot_id:
        stmt = stmt.where(StockMovement.lot_id == lot_id)
    elif material_id:
        stmt = stmt.where(StockMovement.material_id == material_id)
    # created_at làm tiêu chí phụ khi ts trùng nhau (VD approve_sang_ngang gán transfer.ts = đúng
    # ts của receipt gốc, xem _transfer_lot) — SQL không đảm bảo thứ tự giữa các dòng cùng ts.
    movements = db.execute(stmt.order_by(StockMovement.ts, StockMovement.created_at)).scalars().all()
    bal = 0.0
    out = []
    for m in movements:
        if m.movement_type in ("receipt", "return"):
            sign = 1
        elif m.movement_type == "issue":
            sign = -1
        elif m.movement_type == "adjust":
            if m.location_to and not m.location_from:
                sign = 1
            elif m.location_from and not m.location_to:
                sign = -1
            else:
                sign = 0
        else:
            sign = 0
        bal += sign * m.quantity
        out.append({"ts": m.ts, "type": m.movement_type, "lot_code": m.lot_code,
                    "in": m.quantity if sign > 0 else 0, "out": m.quantity if sign < 0 else 0,
                    "balance": round(bal, 4), "uom": m.uom, "mode": m.mode,
                    "reason": m.reason, "actor": m.actor})
    return out


def expiry_report(db: Session, warn_days: int = 30) -> list[dict]:
    """Xem hạn sử dụng nguyên vật liệu còn tồn kho: phân loại ok / sắp hết hạn / hết hạn.
    Chỉ xét lô NVL (material_id) — lô thành phẩm/bán thành phẩm dùng bảng này chung nhưng
    không có ý nghĩa "hạn dùng NVL" ở đây."""
    now = utcnow()
    lots = db.execute(
        select(MaterialLot).where(MaterialLot.expiry.isnot(None), MaterialLot.quantity > 0,
                                  MaterialLot.material_id.isnot(None))
        .order_by(MaterialLot.expiry)
    ).scalars().all()
    mat_by_id = {m.material_id: m for m in db.execute(select(Material)).scalars().all()}
    out = []
    for lot in lots:
        exp = lot.expiry
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=now.tzinfo)
        days = (exp - now).days
        status = "expired" if days < 0 else ("near" if days <= warn_days else "ok")
        mat = mat_by_id.get(lot.material_id)
        out.append({"lot_code": lot.lot_code, "material_code": mat.code if mat else None,
                    "material_name": mat.name if mat else None, "quantity": lot.quantity, "uom": lot.uom,
                    "expiry": lot.expiry, "days_left": days, "status": status, "location": lot.location})
    return out


def _consumed_lot_edges(db: Session, since: datetime, until: datetime = None) -> list:
    """NVL tiêu thụ vào Mẻ sản xuất (services/batches.py::consume_lot, pipeline "Mẻ sản xuất"
    MỚI) trong kỳ — hàm đó CHỈ tạo GenealogyEdge(relation="consume"), KHÔNG tạo StockMovement
    như warehouse.issue() (khác nhánh pipeline CŨ add_brew_material/add_filter_material/
    add_bottle_material — các hàm đó gọi warehouse.issue() nên ĐÃ có StockMovement("issue")
    riêng, cũng tạo thêm GenealogyEdge(consume) nhưng với to_type khác ("brew_batch"/"filter"/
    "bottle"), lọc CHỈ to_type="batch" ở đây để không cộng trùng 2 lần cho nhánh cũ.

    Trả về list[(GenealogyEdge, MaterialLot, ngày_cấp)] — `ngày_cấp` = `batch.start_at` ("Ngày
    cấp" — ngày mẻ THỰC SỰ bắt đầu nấu, có thể khai lùi ngày), fallback `edge.event_time` nếu mẻ
    chưa khai start_at (dữ liệu cũ). Lọc theo `ngày_cấp` (KHÔNG phải `event_time` — giờ bấm nút
    cấp liệu thật) — yêu cầu người dùng 2026-09-15: "ngày trừ tồn kho là ngày cấp liệu", phải
    tính đúng và nhất quán vào CẢ báo cáo xuất-nhập-tồn (inventory_report) LẪN Sổ chi tiết vật tư
    (material_transaction_detail), không chỉ riêng "Tồn kho tính đến ngày" (_material_balances_
    as_of/_lot_balances_as_of, xem _nau_consume_as_of — đã sửa trước, cùng nguyên tắc). Bug thực
    tế đã gặp trước đó: cả năm 2026 báo "Xuất: 0" cho 1 vật tư dù có lô đã dùng hết (tiêu thụ qua
    consume_lot) — yêu cầu người dùng 2026-09-05: "trong báo cáo xuất nhập tồn phải có chứ"."""
    # `since`/`until` có thể đến thẳng từ query param HTTP (routers/warehouse.py::report/
    # report_material_detail nhận `datetime` không bắt buộc offset) -> naive nếu người gọi
    # không kèm "+00:00"/"Z" — trong khi supply_date (start_at/event_time, cột UTCDateTime())
    # LUÔN aware khi đọc từ CSDL. So sánh naive với aware raise TypeError thẳng, sập cả báo cáo
    # (bug thực tế đã gặp: BC nhập-xuất-tồn/Sổ chi tiết vật tư phân xưởng lỗi 500 ngay khi kỳ
    # báo cáo phủ tới 1 mẻ Nấu đã cấp liệu qua pipeline "Mẻ sản xuất" mới) — chuẩn hoá về aware
    # (coi naive = UTC, mirror cách issue() xử lý issued_at) ngay từ đầu hàm.
    now_tz = utcnow().tzinfo
    if since.tzinfo is None:
        since = since.replace(tzinfo=now_tz)
    if until is not None and until.tzinfo is None:
        until = until.replace(tzinfo=now_tz)
    stmt = select(GenealogyEdge, MaterialLot, BatchExecution.start_at).join(
        MaterialLot, MaterialLot.lot_id == GenealogyEdge.from_id
    ).join(BatchExecution, BatchExecution.batch_id == GenealogyEdge.to_id
    ).where(GenealogyEdge.from_type == "lot", GenealogyEdge.to_type == "batch",
            GenealogyEdge.relation == GenealogyRelation.CONSUME.value)
    out = []
    for edge, lot, start_at in db.execute(stmt).all():
        supply_date = start_at or edge.event_time
        if supply_date < since:
            continue
        if until and supply_date > until:
            continue
        out.append((edge, lot, supply_date))
    return out


def _blank_movement_agg() -> dict:
    return {"receipt": 0.0, "issue": 0.0, "return": 0.0,
            "receipt_first": None, "receipt_last": None,
            "issue_first": None, "issue_last": None}


def _touch_movement_agg(agg_row: dict, kind: str, qty: float, ts) -> None:
    """Cộng dồn số lượng VÀ cập nhật mốc ngày đầu/cuối cho inventory_report/lot_inventory_report
    — kind "receipt"/"return" tính vào mốc "nhập" hiển thị, "issue" tính vào mốc "xuất" (yêu cầu
    người dùng 2026-09-06: "thiếu ngày tháng nhập, xuất" trên BC nhập-xuất-tồn — trước đây chỉ
    cộng dồn số lượng cả kỳ, không biết giao dịch xảy ra khoảng nào)."""
    agg_row[kind] += qty
    date_key = "receipt" if kind in ("receipt", "return") else "issue"
    first_k, last_k = f"{date_key}_first", f"{date_key}_last"
    if agg_row[first_k] is None or ts < agg_row[first_k]:
        agg_row[first_k] = ts
    if agg_row[last_k] is None or ts > agg_row[last_k]:
        agg_row[last_k] = ts


def material_transaction_detail(db: Session, material_id: str, date_from: datetime, date_to: datetime,
                                location: str = None) -> dict:
    """"Sổ chi tiết vật tư" — TỪNG chứng từ Nhập/Xuất/Điều chuyển (StockMovement) VÀ Cấp liệu vào
    mẻ Nấu (GenealogyEdge consume, to_type="batch" — pipeline "Mẻ sản xuất" không tạo
    StockMovement riêng, xem _consumed_lot_edges) trong kỳ, kèm Tồn đầu kỳ + Tồn luỹ kế theo
    từng dòng — khớp ĐÚNG số "Nhập"/"Xuất" đã hiển thị ở inventory_report() (bấm vào 1 mã ở BC
    nhập-xuất-tồn ra đúng sổ chi tiết như phần mềm kế toán, yêu cầu người dùng 2026-09-14)."""
    workshop = _is_workshop_location(location) if location else None
    stmt = select(StockMovement).where(StockMovement.material_id == material_id,
                                       StockMovement.ts >= date_from, StockMovement.ts <= date_to)
    moves = db.execute(stmt.order_by(StockMovement.ts, StockMovement.created_at)).scalars().all()
    hidden_ids = _reversed_movement_ids(moves)
    # Cột "Diễn giải" của chứng từ "Xuất theo đề nghị" vốn ghi cứng "(dòng N, duyệt cả phiếu)"
    # (services/warehouse.py::fulfill_request_line/fulfill_all_lines) — không có ý nghĩa nghiệp
    # vụ với người xem Sổ chi tiết vật tư (chỉ là số thứ tự dòng nội bộ), thay bằng Ghi chú thật
    # của phiếu đề nghị (MaterialRequest.note) nếu có khai (yêu cầu người dùng 2026-09-23: "bỏ chỗ
    # khoanh đỏ, thêm vào đó ghi chú của phiếu").
    xtdn_request_ids = {m.request_id for m in moves if m.mode == "xuat_theo_de_nghi" and m.request_id}
    xtdn_requests = {r.request_id: r for r in db.execute(
        select(MaterialRequest).where(MaterialRequest.request_id.in_(xtdn_request_ids))).scalars().all()} \
        if xtdn_request_ids else {}
    rows = []
    for m in moves:
        if m.movement_id in hidden_ids:
            continue
        if m.movement_type == "transfer":
            if not location:
                continue   # không đổi tổng tồn toàn nhà máy -> chỉ có ý nghĩa khi đã lọc 1 kho
            arriving = _is_workshop_location(m.location_to) == workshop
            leaving = _is_workshop_location(m.location_from) == workshop
            if not (arriving or leaving):
                continue
            sign = 1 if arriving else -1
        else:
            loc = m.location_to if m.movement_type in ("receipt", "return") else m.location_from
            if location and _is_workshop_location(loc) != workshop:
                continue
            sign = 1 if m.movement_type in ("receipt", "return") else -1
        reason = m.reason
        if m.mode == "xuat_theo_de_nghi" and m.request_id in xtdn_requests:
            req = xtdn_requests[m.request_id]
            reason = f"Xuất theo đề nghị {req.request_code}" + (f" — {req.note}" if req.note else "")
        rows.append({"ts": m.ts, "type": m.movement_type, "lot_code": m.lot_code,
                    "quantity": m.quantity * sign, "uom": m.uom,
                    "location_from": m.location_from, "location_to": m.location_to,
                    "mode": m.mode, "reason": reason, "actor": m.actor})
    batch_ids = set()
    consume_rows = []
    for edge, lot, supply_date in _consumed_lot_edges(db, date_from, date_to):
        if lot.material_id != material_id:
            continue
        if location and _is_workshop_location(lot.location) != workshop:
            continue
        batch_ids.add(edge.to_id)
        consume_rows.append((edge, lot, supply_date))
    batches = {b.batch_id: b for b in db.execute(
        select(BatchExecution).where(BatchExecution.batch_id.in_(batch_ids))).scalars().all()} if batch_ids else {}
    for edge, lot, supply_date in consume_rows:
        batch = batches.get(edge.to_id)
        # ts = "Ngày cấp" (supply_date — batch.start_at), KHÔNG phải edge.event_time (giờ bấm nút
        # thật) — nhất quán với opening_balance ở dưới (stock_on_hand_as_of cũng đã dùng
        # batch.start_at qua _nau_consume_as_of, xem _consumed_lot_edges).
        rows.append({"ts": supply_date, "type": "consume", "lot_code": lot.lot_code,
                    "quantity": -(edge.quantity or 0.0), "uom": edge.uom or lot.uom,
                    "location_from": lot.location, "location_to": None,
                    "mode": "cap_lieu", "actor": None,
                    "reason": f"Cấp liệu mẻ nấu {batch.batch_code}" if batch else "Cấp liệu mẻ nấu"})
    rows.sort(key=lambda r: r["ts"])
    opening = 0.0
    for r in stock_on_hand_as_of(db, date_from, location):
        if r["material_id"] == material_id:
            opening = r["on_hand"]
            break
    balance = opening
    for r in rows:
        balance = round(balance + r["quantity"], 4)
        r["balance"] = balance
        r["in"] = r["quantity"] if r["quantity"] > 0 else 0.0
        r["out"] = -r["quantity"] if r["quantity"] < 0 else 0.0
    return {"opening_balance": round(opening, 4), "rows": rows,
            "closing_balance": round(balance, 4)}


# Mã phiếu (MaterialRequest/TransferKcPxRequest/TransferPxRequest/SangNgangRequest...) đều sinh
# theo cùng khuôn "PREFIX-YYYYMMDD-XXXXX" (VD "DN-20260917-3D166", xem create_request/
# create_transfer_kcpx_request/...) — dùng để khớp CHÍNH XÁC 1 cặp "Hoàn tác" với ĐÚNG giao dịch
# gốc mà nó hoàn tác, xem _reversed_movement_ids.
_REQUEST_CODE_RE = re.compile(r'[A-Z]{2,6}-\d{8}-[0-9A-F]{5}')


def _reversed_movement_ids(moves: list) -> set:
    """Trả về set `movement_id` cần ẨN khỏi MỌI báo cáo Nhập/Xuất — các cặp "điều chuyển đi rồi
    hoàn tác ngay sau đó" (net = 0, tồn kho chưa hề thật sự tăng lên/mất đi lâu dài — VD "Xuất
    theo đề nghị" rồi bị "Hoàn tác"). Dùng CHUNG cho `material_transaction_detail`/
    `inventory_report`/`lot_inventory_report` để 3 báo cáo LUÔN khớp đúng 1 con số Nhập/Xuất
    (yêu cầu người dùng 2026-09-14: "bấm vào 1 mã ở BC nhập-xuất-tồn ra đúng sổ chi tiết") —
    trước đây chỉ `material_transaction_detail` có cơ chế này (hàm cũ
    `_hide_reversed_transfer_pairs`, chỉ nhận list rows đã build sẵn của riêng hàm đó), 2 báo cáo
    kia cộng thô toàn bộ StockMovement nên bị lệch số Nhập/Xuất gộp dù Tồn cuối vẫn đúng (bug
    thực tế phát hiện 2026-09-29: vật tư 2NP73 báo Nhập 5.9 ở BC nhập-xuất-tồn nhưng Sổ chi tiết
    chỉ 3.4 — do BC nhập-xuất-tồn đếm luôn cả 1 cặp Xuất theo đề nghị + Hoàn tác của chính nó).
    Nhận thẳng `moves` (list[StockMovement] bất kỳ thứ tự, hàm tự sort theo ts/created_at) thay
    vì list rows đã build sẵn — gọi TRƯỚC khi tổng hợp/build rows, để mọi nơi dùng đúng 1 nguồn.

    Ghép cặp qua 2 cơ chế:
      1. `reversal_of` (undo_issue ghi FK thẳng tới StockMovement gốc) — đáng tin nhất.
      2. Cùng `lot_code` + cùng `quantity` (StockMovement.quantity luôn dương, không cần đảo dấu)
         + dòng sau có `reason` bắt đầu "Hoàn tác" — dùng cho hoàn tác điều chuyển/xuất theo đề
         nghị (undo_fulfill_line/undo_transfer_px_request/undo_sang_ngang không ghi
         `reversal_of`, chỉ có tiền tố "Hoàn tác" trong `reason`). BẮT BUỘC khớp thêm đúng MÃ
         PHIẾU trích từ `reason` (nếu trích được ở cả 2 phía) — chỉ khớp lot_code+số lượng KHÔNG
         đủ khi 1 lô bị rút NHIỀU LẦN CÙNG SỐ LƯỢNG cho các phiếu KHÁC nhau (VD "duyệt cả phiếu"
         rút cùng lúc 45kg cho 3 phiếu khác nhau từ cùng 1 lô) — dễ ghép nhầm "Hoàn tác của phiếu
         A" với "Xuất của phiếu B" (bug thực tế phát hiện 2026-09-24: DN-20260917-3D166 đã hoàn
         tác thật nhưng Sổ chi tiết vật tư ẩn nhầm phiếu KHÁC — chưa hề hoàn tác — rồi để lộ đúng
         phiếu đã hoàn tác, gây hiểu lầm "chưa hoàn tác" dù đã hoàn tác)."""
    ordered = sorted(moves, key=lambda m: (m.ts, m.created_at))
    by_movement_id = {m.movement_id: m for m in ordered}
    hidden = set()
    for m in ordered:
        if m.reversal_of and m.reversal_of in by_movement_id:
            hidden.add(m.movement_id)
            hidden.add(m.reversal_of)
    used = set()
    for i, m in enumerate(ordered):
        if m.movement_id in hidden or m.movement_type != "transfer" or not (m.reason or "").startswith("Hoàn tác"):
            continue
        i_code_m = _REQUEST_CODE_RE.search(m.reason or "")
        i_code = i_code_m.group(0) if i_code_m else None
        for j in range(i - 1, -1, -1):
            cand = ordered[j]
            if cand.movement_id in hidden or cand.movement_id in used or cand.movement_type != "transfer":
                continue
            if (cand.reason or "").startswith("Hoàn tác"):
                continue
            if cand.lot_code != m.lot_code or abs(cand.quantity - m.quantity) >= 1e-9:
                continue
            if i_code:
                j_code_m = _REQUEST_CODE_RE.search(cand.reason or "")
                j_code = j_code_m.group(0) if j_code_m else None
                if j_code and j_code != i_code:
                    continue
            hidden.add(m.movement_id)
            hidden.add(cand.movement_id)
            used.add(cand.movement_id)
            break
    return hidden


def inventory_report(db: Session, days: int = 30, location: str = None,
                     date_from: datetime = None, date_to: datetime = None) -> list[dict]:
    """BC nhập-xuất-tồn trong kỳ: tổng nhập, tổng xuất, tồn hiện tại theo vật tư (lọc theo kho
    nếu truyền `location`: nhập tính theo location_to, xuất theo location_from). Khoảng thời
    gian ưu tiên `date_from`/`date_to` nếu truyền, ngược lại dùng `days` gần nhất tính tới hiện tại.

    Vật tư được liệt kê là HỢP của (1) vật tư còn tồn tại kho được lọc và (2) vật tư có giao
    dịch trong kỳ — trước đây chỉ lấy theo (1) nên vật tư nhập rồi chuyển hết đi trong kỳ (VD
    "Xuất sang ngang": nhập vào Kho công ty rồi chuyển thẳng sang Kho phân xưởng luôn) không còn
    tồn tại Kho công ty nên biến mất khỏi báo cáo dù có phát sinh nhập/xuất thật trong kỳ.

    Bỏ qua các cặp "Xuất theo đề nghị/Điều chuyển rồi Hoàn tác" (`_reversed_movement_ids`) —
    khớp đúng số Nhập/Xuất với `material_transaction_detail` (Sổ chi tiết vật tư), theo đúng
    tài liệu ghi ở đó (yêu cầu người dùng 2026-09-14: 2 báo cáo phải khớp nhau). Trước đây hàm
    này cộng thô, đếm dư cả 2 chiều của cặp đã tự triệt tiêu — Tồn cuối vẫn đúng (không đổi) vì
    tổng Nhập-Xuất net vẫn = 0, chỉ có số gộp (gross) Nhập/Xuất riêng lẻ bị thổi phồng sai (bug
    thực tế phát hiện 2026-09-29, vật tư 2NP73)."""
    since = date_from or (utcnow() - timedelta(days=days))
    until = date_to
    on_hand = {r["material_id"]: r for r in stock_on_hand(db, location)}
    stmt = select(StockMovement).where(StockMovement.ts >= since)
    if until:
        stmt = stmt.where(StockMovement.ts <= until)
    moves = db.execute(stmt).scalars().all()
    hidden_ids = _reversed_movement_ids(moves)
    workshop = _is_workshop_location(location) if location else None
    _blank_agg, _touch = _blank_movement_agg, _touch_movement_agg
    agg = {}
    for m in moves:
        if m.material_id is None or m.movement_id in hidden_ids:
            continue
        # Chỉ chạm vào `agg` (kể cả setdefault) SAU KHI đã xác định giao dịch thực sự thuộc kho
        # đang lọc — nếu setdefault chạy trước rồi mới `continue` khi không khớp kho, vật tư vẫn
        # để lại 1 dòng agg toàn số 0, khiến `mat_ids` (hợp với on_hand) lẫn cả vật tư không hề
        # có giao dịch nào ở kho này (bug thực tế: vật tư chỉ nhập ở Kho công ty vẫn xuất hiện
        # trong báo cáo lọc theo Kho phân xưởng với các cột đều = 0).
        if m.movement_type == "transfer":
            # Chuyển kho không đổi tổng tồn toàn nhà máy nên chỉ có ý nghĩa khi báo cáo đã lọc
            # theo 1 kho cụ thể — khi đó "chuyển ra khỏi kho này" tính như xuất, "chuyển vào kho
            # này" tính như nhập (VD "Xuất sang ngang"/"Điều chuyển": tăng tồn kho đích, giảm tồn
            # kho nguồn), y hệt cách receipt/issue thường đã lọc theo location_to/location_from.
            if not location:
                continue
            if _is_workshop_location(m.location_to) == workshop:
                _touch(agg.setdefault(m.material_id, _blank_agg()), "receipt", m.quantity, m.ts)
            elif _is_workshop_location(m.location_from) == workshop:
                _touch(agg.setdefault(m.material_id, _blank_agg()), "issue", m.quantity, m.ts)
            continue
        if location:
            loc = m.location_to if m.movement_type in ("receipt", "return") else m.location_from
            if _is_workshop_location(loc) != workshop:
                continue
        if m.movement_type in ("receipt", "issue", "return"):
            _touch(agg.setdefault(m.material_id, _blank_agg()), m.movement_type, m.quantity, m.ts)
    for edge, lot, supply_date in _consumed_lot_edges(db, since, until):
        if location and _is_workshop_location(lot.location) != workshop:
            continue
        _touch(agg.setdefault(lot.material_id, _blank_agg()), "issue", edge.quantity or 0.0, supply_date)
    mat_ids = set(on_hand) | set(agg)
    mats = {mt.material_id: mt for mt in db.execute(
        select(Material).where(Material.material_id.in_(mat_ids))).scalars().all()} if mat_ids else {}
    out = []
    for mid in mat_ids:
        oh = on_hand.get(mid)
        if oh is None:
            mat = mats.get(mid)
            oh = {"material_id": mid, "material_code": mat.code if mat else mid,
                  "material_name": mat.name if mat else "", "on_hand": 0.0, "actual_total": 0.0,
                  "pending_qc": 0.0, "uom": mat.uom if mat else "", "category": mat.category if mat else None,
                  "stock_min": None, "low_stock": False}
        a = agg.get(mid, _blank_agg())
        out.append({**oh, "received": round(a["receipt"] + a["return"], 4),
                    "issued": round(a["issue"], 4),
                    "receipt_first": a["receipt_first"], "receipt_last": a["receipt_last"],
                    "issue_first": a["issue_first"], "issue_last": a["issue_last"]})
    return sorted(out, key=lambda x: x["material_code"])


def lot_inventory_report(db: Session, days: int = 30, location: str = None,
                         date_from: datetime = None, date_to: datetime = None) -> list[dict]:
    """BC nhập-xuất-tồn trong kỳ THEO TỪNG LÔ — mirror inventory_report nhưng nhóm theo lot_id
    thay vì material_id, để tra được đúng 1 lô cụ thể đã nhập/xuất bao nhiêu, kể cả lô đã dùng
    hết (quantity=0, không còn hiện ở "Xem tồn kho" — yêu cầu người dùng 2026-09-05: tra 1 lô
    NVL đã hết vẫn phải thấy được ở đâu đó ngoài Truy xuất từng lô một). Cũng bỏ qua cặp "Xuất
    theo đề nghị/Điều chuyển rồi Hoàn tác" như inventory_report — xem `_reversed_movement_ids`."""
    since = date_from or (utcnow() - timedelta(days=days))
    until = date_to
    workshop = _is_workshop_location(location) if location else None

    all_lots = db.execute(select(MaterialLot)).scalars().all()
    lots_by_id = {l.lot_id: l for l in all_lots}
    _blank_agg, _touch = _blank_movement_agg, _touch_movement_agg

    stmt = select(StockMovement).where(StockMovement.ts >= since)
    if until:
        stmt = stmt.where(StockMovement.ts <= until)
    moves = db.execute(stmt).scalars().all()
    hidden_ids = _reversed_movement_ids(moves)
    agg: dict[str, dict] = {}
    for m in moves:
        if not m.lot_id or m.movement_id in hidden_ids:
            continue
        if m.movement_type == "transfer":
            if not location:
                continue
            if _is_workshop_location(m.location_to) == workshop:
                _touch(agg.setdefault(m.lot_id, _blank_agg()), "receipt", m.quantity, m.ts)
            elif _is_workshop_location(m.location_from) == workshop:
                _touch(agg.setdefault(m.lot_id, _blank_agg()), "issue", m.quantity, m.ts)
            continue
        if location:
            loc = m.location_to if m.movement_type in ("receipt", "return") else m.location_from
            if _is_workshop_location(loc) != workshop:
                continue
        if m.movement_type in ("receipt", "issue", "return"):
            _touch(agg.setdefault(m.lot_id, _blank_agg()), m.movement_type, m.quantity, m.ts)
    for edge, lot, supply_date in _consumed_lot_edges(db, since, until):
        if location and _is_workshop_location(lot.location) != workshop:
            continue
        _touch(agg.setdefault(lot.lot_id, _blank_agg()), "issue", edge.quantity or 0.0, supply_date)

    if location:
        current_ids = {l.lot_id for l in all_lots if l.quantity > 0 and _is_workshop_location(l.location) == workshop}
    else:
        current_ids = {l.lot_id for l in all_lots if l.quantity > 0}
    lot_ids = set(agg) | current_ids
    mat_ids = {lots_by_id[lid].material_id for lid in lot_ids if lots_by_id.get(lid) and lots_by_id[lid].material_id}
    mats = {mt.material_id: mt for mt in db.execute(
        select(Material).where(Material.material_id.in_(mat_ids))).scalars().all()} if mat_ids else {}
    out = []
    for lid in lot_ids:
        lot = lots_by_id.get(lid)
        if not lot:
            continue
        a = agg.get(lid, _blank_agg())
        mat = mats.get(lot.material_id)
        out.append({
            "lot_id": lot.lot_id, "lot_code": lot.lot_code,
            "material_id": lot.material_id, "material_code": mat.code if mat else (lot.material_id or ""),
            "material_name": mat.name if mat else "", "uom": lot.uom,
            "location": lot.location, "status": lot.status,
            "on_hand": round(lot.quantity, 4),
            "receipt_first": a["receipt_first"], "receipt_last": a["receipt_last"],
            "issue_first": a["issue_first"], "issue_last": a["issue_last"],
            "received": round(a["receipt"] + a["return"], 4),
            "issued": round(a["issue"], 4),
        })
    return sorted(out, key=lambda x: (x["material_code"], x["lot_code"]))


def _lot(db, lot_id):
    lot = db.get(MaterialLot, lot_id)
    if not lot:
        raise NotFoundError("Lô không tồn tại.")
    return lot


def _lock_lot(db, lot_id):
    """Mirror _lot() nhưng khóa hàng THẬT (lock_for_update — WITH (UPDLOCK, ROWLOCK) trên MSSQL,
    xem common.py::lock_for_update) — dùng để đọc lô TRƯỚC khi kiểm tra quyền/trạng thái/tồn
    (early validation) VÀ trước khi ghi trực tiếp các cột khác quantity (VD lot.location ở
    transfer() — xem sự cố production 2026-12-12, with_for_update() một mình không khoá gì trên
    SQL Server). Riêng phần ghi quantity do _adjust_lot_quantity_atomic() đảm nhiệm bằng 1 UPDATE
    nguyên tử ngay trên CSDL (rà soát 2026-12, lỗi #1: "hai người cấp cùng lúc 30kg cho mẻ A và
    mẻ B, lô hiện 70kg dù đã xuất 60kg") — không phụ thuộc khóa SELECT ở đây."""
    lot = db.execute(lock_for_update(select(MaterialLot).where(
        MaterialLot.lot_id == lot_id), MaterialLot)).scalar_one_or_none()
    if not lot:
        raise NotFoundError("Lô không tồn tại.")
    return lot


def _adjust_lot_quantity_atomic(db: Session, lot_id: str, delta: float) -> MaterialLot:
    """Cộng/trừ MaterialLot.quantity bằng 1 UPDATE nguyên tử ngay trên CSDL (SET quantity =
    ROUND(quantity + :delta, 4) WHERE lot_id = :id AND quantity + :delta >= -epsilon), kiểm
    rowcount — THAY cho pattern SELECT...with_for_update() rồi gán lại quantity trong Python.
    UPDATE nguyên tử đúng bất kể dialect/driver có hỗ trợ lock dòng thật hay không: 2 giao dịch
    cùng sửa 1 lô luôn tuần tự hoá ở cấp DB (transaction sau phải đợi transaction trước commit/
    rollback mới được tiếp tục UPDATE cùng dòng), không phụ thuộc with_for_update() (xem _lock_lot).

    delta < 0 mà vượt tồn hiện có (đã bị giao dịch khác trừ trước, dù lúc đọc đầu hàm còn đủ) sẽ
    làm rowcount=0 — raise DomainError thay vì âm thầm ghi số âm.

    Trả lại MaterialLot đã refresh từ CSDL — LUÔN dùng lại object này (không dùng tiếp object
    `lot` cũ đã đọc trước khi gọi hàm, giá trị quantity trên đó không còn đáng tin)."""
    result = db.execute(
        update(MaterialLot)
        .where(MaterialLot.lot_id == lot_id, MaterialLot.quantity + delta >= -1e-6)
        .values(quantity=func.round(MaterialLot.quantity + delta, 4))
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        lot = db.get(MaterialLot, lot_id)
        if not lot:
            raise NotFoundError("Lô không tồn tại.")
        db.refresh(lot)
        raise DomainError(
            f"Không đủ tồn ở lô {lot.lot_code} (hiện còn {lot.quantity:g} {lot.uom}) — có thể vừa "
            "bị giao dịch khác làm thay đổi tồn kho, vui lòng tải lại và thử lại thao tác.")
    lot = db.get(MaterialLot, lot_id)
    db.refresh(lot)
    return lot


# ---- Đề nghị nhận kho (phân xưởng → kho công ty) ----
# 1 phiếu (MaterialRequest) có thể gồm nhiều dòng vật tư khác nhau (MaterialRequestLine);
# mỗi dòng xử lý duyệt/từ chối độc lập vì mỗi vật tư cần chọn lô riêng.

def _line_dict(db: Session, line: MaterialRequestLine, requested_receipt_date=None, cache: dict = None,
               stock_as_of_bulk: dict = None, lot_codes_bulk: dict = None) -> dict:
    # fulfilled_lot_id/fulfilled_qty chỉ giữ lô CUỐI CÙNG đã dùng (schema cũ, 1 dòng = 1 lô) —
    # từ khi fulfill_all_lines hỗ trợ tách 1 dòng thành NHIỀU lô theo FIFO (yêu cầu người dùng
    # 2026-09-18, xem fulfill_all_lines), danh sách ĐẦY ĐỦ các lô thực đã dùng cho dòng này lấy
    # lại từ StockMovement (mỗi lượt transfer() đều ghi request_line_id) thay vì đổi schema.
    # `lot_codes_bulk` (tùy chọn, {line_id: [lot_code,...]}) — list_requests tự tải HÀNG LOẠT 1
    # lần cho mọi dòng fulfilled thay vì mỗi dòng 1 truy vấn riêng (audit hiệu năng 2026-12-02).
    if lot_codes_bulk is not None:
        lot_codes = lot_codes_bulk.get(line.line_id, [])
    else:
        lot_codes = []
        if line.status == "fulfilled":
            lot_codes = [r[0] for r in db.execute(
                select(StockMovement.lot_code).where(
                    StockMovement.request_line_id == line.line_id, StockMovement.movement_type == "transfer")
                .order_by(StockMovement.created_at)).all()]
    # "Tồn kho công ty (tại ngày đề nghị)" — hiển thị đúng con số dùng để chặn tạo/sửa phiếu
    # (_stock_at_company_as_of/_stock_at_company), để người dùng thấy TRƯỚC khi bấm lưu thay vì
    # chỉ biết qua thông báo lỗi (yêu cầu người dùng 2026-09-23: "thêm cho tôi 1 cột tồn kho tại
    # kho công ty tại thời điểm ngày đề nghị nhận kho"). `cache` (tùy chọn, xem _stock_at_company_as_of)
    # — truyền qua để tái dùng kết quả dựng lại tồn kho giữa nhiều dòng/phiếu CÙNG 1
    # requested_receipt_date thay vì quét lại toàn bộ StockMovement mỗi dòng (2026-10-01, audit
    # hiệu năng "Xuất theo đề nghị" — 46 phiếu × nhiều dòng/phiếu từng mất >20s vì gọi lặp lại).
    # `stock_as_of_bulk` (tùy chọn, {(material_id, requested_receipt_date): tồn}) — list_requests
    # tự tính HÀNG LOẠT qua _stock_at_company_as_of_bulk (CHỈ quét lịch sử vật tư liên quan, 1 lần
    # cho CẢ TRANG) thay vì gọi _stock_at_company_as_of quét TOÀN NHÀ MÁY riêng cho từng dòng/phiếu
    # — root cause GET /warehouse/requests mất 26s/175 phiếu (audit hiệu năng 2026-12-02, gần như
    # không phiếu nào trùng "Ngày đề nghị nhận kho" nên `cache` theo as_of trùng hệt gần như vô
    # dụng ở quy mô đó).
    if stock_as_of_bulk is not None and requested_receipt_date is not None:
        company_stock_as_of = stock_as_of_bulk.get((line.material_id, requested_receipt_date))
    else:
        company_stock_as_of = (_stock_at_company_as_of(db, line.material_id, requested_receipt_date, cache)
                               if requested_receipt_date is not None else _stock_at_company(db, line.material_id))
    return {"line_id": line.line_id, "request_id": line.request_id, "seq": line.seq,
            "material_id": line.material_id, "quantity": line.quantity, "uom": line.uom,
            "preferred_lot_id": line.preferred_lot_id, "status": line.status,
            "fulfilled_lot_id": line.fulfilled_lot_id, "fulfilled_qty": line.fulfilled_qty,
            "fulfilled_lot_codes": lot_codes,
            "fulfilled_by": line.fulfilled_by, "fulfilled_at": line.fulfilled_at, "reason": line.reason,
            "fifo_ok": line.fifo_ok, "company_stock_as_of": company_stock_as_of}


def _source_label(db: Session, source_type: str, source_id: str) -> Optional[str]:
    """Nhãn hiển thị cho nguồn gắn kèm phiếu (Lệnh nấu) — chỉ để hiển thị, không raise nếu
    nguồn đã bị xoá (phiếu cũ vẫn xem được bình thường)."""
    if not source_type or not source_id:
        return None
    if source_type == "brew_order":
        order = db.get(BrewOrder, source_id)
        return f"Lệnh nấu {order.order_code}" if order else None
    if source_type == "batch_filter_order":
        order = db.get(BatchFilterOrder, source_id)
        return f"Lệnh lọc {order.order_code}" if order else None
    return None


def _request_dict(db: Session, req: MaterialRequest, lines: list[MaterialRequestLine], cache: dict = None,
                  source_label_bulk: dict = None, stock_as_of_bulk: dict = None, lot_codes_bulk: dict = None) -> dict:
    # `cache`: dict dùng chung cho _stock_at_company_as_of (mặc định tự tạo riêng cho phiếu này
    # nếu không được truyền sẵn — MỌI dòng của CÙNG 1 phiếu luôn cùng 1 requested_receipt_date,
    # nên dựng lại tồn kho 1 lần là đủ cho cả phiếu thay vì lặp lại theo từng dòng).
    if cache is None:
        cache = {}
    # `source_label_bulk` (tùy chọn, {(source_type, source_id): nhãn}) — list_requests tự tải
    # HÀNG LOẠT BrewOrder/BatchFilterOrder 1 lần cho CẢ TRANG thay vì mỗi phiếu 1 truy vấn riêng
    # qua _source_label (audit hiệu năng 2026-12-02 — hầu hết phiếu đều gắn Lệnh nấu).
    if source_label_bulk is not None:
        source_label = source_label_bulk.get((req.source_type, req.source_id))
    else:
        source_label = _source_label(db, req.source_type, req.source_id)
    return {"request_id": req.request_id, "request_code": req.request_code, "note": req.note,
            "requested_by": req.requested_by, "requested_at": req.requested_at,
            "requested_receipt_date": req.requested_receipt_date,
            "source_type": req.source_type, "source_id": req.source_id,
            "source_label": source_label,
            "lines": [_line_dict(db, l, req.requested_receipt_date, cache, stock_as_of_bulk, lot_codes_bulk)
                     for l in sorted(lines, key=lambda l: l.seq)]}


def _stock_at_company(db: Session, material_id: str) -> float:
    """Tổng tồn KHẢ DỤNG của 1 vật tư tại Kho công ty (dùng để chặn đề nghị vượt tồn) — loại
    trừ lô đang HOLD/SCRAPPED, nếu không phiếu đề nghị vẫn tạo được nhưng không bao giờ xuất
    nổi vì issue()/transfer() chặn lô hold (mirror material_fifo_detail đã lọc đúng).

    Lọc kho bằng PYTHON (`_asof_loc_matcher`) — xem lý do ở stock_on_hand (SỬA 2026-09-15)."""
    loc_matches = _asof_loc_matcher("Kho công ty")
    rows = db.execute(
        select(MaterialLot.quantity, MaterialLot.location).where(
            MaterialLot.material_id == material_id,
            MaterialLot.status.in_([LotStatus.AVAILABLE.value, LotStatus.RELEASED.value]))
    ).all()
    return sum(q for q, loc in rows if loc_matches(loc)) or 0.0


def _stock_at_company_as_of(db: Session, material_id: str, ts, cache: dict = None) -> float:
    """Tổng tồn tại Kho công ty của 1 vật tư tính đến hết `ts` — dùng để chặn TẠO/SỬA Đề nghị
    nhận kho không vượt quá tồn TẠI ĐÚNG "Ngày đề nghị nhận kho" đang khai, không phải tồn thật
    HIỆN TẠI (mirror as_of dispense.py/fulfill_request_line's as-of check) — yêu cầu người dùng
    2026-09-19: "Khi tạo đề nghị nhận kho, nếu ... vật tư tồn trong công ty kho tính tại ngày
    giờ đề nghị nhận không đủ, thì không cho tạo phiếu đề nghị nhận."

    `lot_on_hand_as_of` quét lại TOÀN BỘ StockMovement mỗi lần gọi (dựng lại lịch sử từ đầu) —
    tốn dần theo thời gian khi bảng StockMovement lớn lên. `cache` (tùy chọn, dict do caller tự
    tạo/giữ) ghi nhớ kết quả theo `ts` để TÁI DÙNG giữa nhiều lần gọi CÙNG 1 mốc `ts` (VD nhiều
    dòng/nhiều phiếu cùng 1 "Ngày đề nghị nhận kho") thay vì quét lại từ đầu mỗi lần — 2026-10-01,
    audit hiệu năng: "Xuất theo đề nghị" (list_requests) từng mất >20s vì gọi hàm này hàng trăm
    lần (mỗi dòng/phiếu 1 lần) với rất nhiều mốc `ts` trùng nhau giữa các dòng/phiếu."""
    if cache is not None:
        if ts not in cache:
            cache[ts] = lot_on_hand_as_of(db, ts, "Kho công ty")
        rows = cache[ts]
    else:
        rows = lot_on_hand_as_of(db, ts, "Kho công ty")
    return round(sum(r["quantity"] for r in rows if r["material_id"] == material_id), 4)


def _aggregate_source_material_lines(db: Session, source_type: str, source_id: str) -> list[dict]:
    """Nhu cầu NVL của 1 Lệnh nấu, gộp theo vật tư (cộng dồn nếu 1 vật tư xuất hiện nhiều
    dòng) — dùng để tự động điền sẵn phiếu đề nghị nhận kho, mirror dữ liệu định mức đã có sẵn
    ở BrewOrderMaterialLine (không tính lại từ công thức, dùng đúng con số đã "chốt" lúc lập
    lệnh). Số lượng lấy đúng bằng qty_from_company (phần đã tính phải lấy tại Kho công ty) chứ
    không phải toàn bộ nhu cầu — phần còn lại đã có sẵn tại Kho phân xưởng nên không cần đề
    nghị nhận thêm.

    Dòng khai theo Nhóm vật tư thay thế (material_id=None, xem models/master.py::MaterialAltGroup)
    KHÔNG được tự chọn hộ 1 mã cụ thể — trả về riêng (is_group=True kèm member_material_ids) để
    router/frontend cảnh báo thủ kho tự chọn mã và số lượng, thay vì âm thầm bỏ qua dòng này."""
    agg: dict[str, dict] = {}
    group_agg: dict[str, dict] = {}

    def _add(material_id: str, material_name: str, uom: str, qty: float) -> None:
        if not material_id or not qty:
            return
        a = agg.setdefault(material_id, {"material_id": material_id, "material_name": material_name,
                                         "uom": uom, "quantity": 0.0})
        a["quantity"] += qty

    def _add_group(group_code: str, group_name: str, member_ids: list, uom: str, qty: float) -> None:
        if not group_code or not qty:
            return
        a = group_agg.setdefault(group_code, {"group_code": group_code, "material_name": group_name,
                                              "member_material_ids": set(), "uom": uom, "quantity": 0.0})
        a["member_material_ids"].update(member_ids or [])
        a["quantity"] += qty

    if source_type == "brew_order":
        from . import brew_order as brew_order_svc
        order = brew_order_svc.get_order(db, source_id)
        for l in order["lines"]:
            if l["is_header"]:
                continue
            # Dòng Nhóm vật tư khai định mức RIÊNG từng thành viên (member_breakdown có
            # qty_per_batch, xem services/brew_order.py::_build_group_line) — MỖI thành viên đã
            # chọn là 1 nhu cầu ĐỘC LẬP với định mức riêng của chính nó (VD 5kg mã A + 6kg mã B,
            # không phải "11kg, mã nào cũng được"), nên đề nghị nhận kho theo TỪNG mã riêng
            # (_add, không qua _add_group/FIFO-across-members) — không được cộng gộp coi như 1
            # nhu cầu chung rồi để mã đầu tiên "ăn hết", mã sau báo "đã đủ từ mã cũ hơn" (sai —
            # cả 2 mã đều thực sự cần dùng đồng thời).
            member_breakdown = l.get("member_breakdown") or []
            if member_breakdown and any(mb.get("qty_per_batch") is not None for mb in member_breakdown):
                for mb in member_breakdown:
                    mqty = mb["qty_from_company"] if mb.get("qty_from_company") is not None else mb["qty_total"]
                    _add(mb["material_id"], mb["material_name"], l["uom"], mqty or 0.0)
                continue
            # Chỉ cần đề nghị đúng phần đã tính phải lấy ở Kho công ty (phần còn lại lấy tại
            # Kho phân xưởng, không cần đề nghị) — xem BrewOrderMaterialLine.qty_from_company.
            # Lệnh cũ (lập trước khi có tính năng tách SL) chưa có giá trị này -> dùng tạm
            # Nhu cầu Tổng mẻ như hành vi cũ.
            qty = l["qty_from_company"] if l.get("qty_from_company") is not None else l["qty_total"]
            if l["material_id"]:
                _add(l["material_id"], l["material_name"], l["uom"], qty or 0.0)
            elif l.get("material_group_code"):
                _add_group(l["material_group_code"], l["material_name"], l.get("member_material_ids"),
                           l["uom"], qty or 0.0)
    elif source_type == "batch_filter_order":
        from . import batch_pipeline as batch_pipeline_svc
        for l in batch_pipeline_svc.list_filter_order_materials(db, source_id):
            # Vật tư dự kiến của Lệnh lọc KHÔNG tách qty_from_company/qty_from_workshop (không
            # có bước chọn FIFO lúc lập lệnh lọc) — dùng thẳng qty_planned, mirror nhánh
            # brew_order phía trên nhưng đơn giản hơn (không có nhóm vật tư thay thế).
            if l.get("material_id"):
                _add(l["material_id"], l["material_name"], l["uom"], l.get("qty_planned") or 0.0)
    else:
        raise DomainError(f"Loại nguồn '{source_type}' không hợp lệ (chỉ nhận brew_order, batch_filter_order).")

    out = []
    for a in agg.values():
        mat = db.get(Material, a["material_id"])
        out.append({"material_id": a["material_id"],
                    "material_code": mat.code if mat else None,
                    "material_name": (mat.name if mat else None) or a["material_name"],
                    "uom": a["uom"] or (mat.uom if mat else "kg"),
                    "quantity": round(a["quantity"], 4), "is_group": False, "group_code": None,
                    "member_material_ids": []})
    for a in group_agg.values():
        out.append({"material_id": None, "material_code": None, "material_name": a["material_name"],
                    "uom": a["uom"] or "kg", "quantity": round(a["quantity"], 4), "is_group": True,
                    "group_code": a["group_code"], "member_material_ids": sorted(a["member_material_ids"])})
    return sorted(out, key=lambda x: x["material_code"] or x["material_name"] or "")


def preview_source_materials(db: Session, source_type: str, source_id: str) -> list[dict]:
    """Xem trước nhu cầu NVL của 1 Lệnh nấu để tự động điền sẵn phiếu đề nghị nhận kho — trả
    về danh sách vật tư gộp, KHÔNG tạo phiếu (người dùng vẫn chỉnh SL/lô trước khi gửi thật,
    giống Xem NVL của Lệnh nấu — routers/orders.py::preview_bom_lines)."""
    if source_type == "brew_order":
        if not db.get(BrewOrder, source_id):
            raise NotFoundError("Lệnh nấu không tồn tại.")
    elif source_type == "batch_filter_order":
        if not db.get(BatchFilterOrder, source_id):
            raise NotFoundError("Lệnh lọc không tồn tại.")
    else:
        raise DomainError(f"Loại nguồn '{source_type}' không hợp lệ (chỉ nhận brew_order, batch_filter_order).")
    return _aggregate_source_material_lines(db, source_type, source_id)


def create_request(db: Session, payload: dict, user: User) -> dict:
    """Phân xưởng tạo 1 phiếu đề nghị nhận kho gồm 1 hoặc nhiều dòng vật tư — tuỳ chọn gắn
    với 1 Lệnh nấu (`source_type`/`source_id`, chỉ để tham chiếu/báo cáo).

    Mỗi dòng không được đề nghị vượt quá tồn kho công ty — tính TẠI ĐÚNG "Ngày đề nghị nhận
    kho" nếu có khai (KHÔNG phải tồn thật hiện tại), chặn ngay từ lúc TẠO phiếu (yêu cầu người
    dùng 2026-09-19: "Khi tạo đề nghị nhận kho, nếu ... vật tư tồn trong công ty kho tính tại
    ngày giờ đề nghị nhận không đủ, thì không cho tạo phiếu đề nghị nhận") — tránh lặp lại đúng
    lớp lỗi đã gặp ở fulfill_request_line/fulfill_all_lines (tồn ảo do khai lùi ngày), lần này
    chặn sớm hơn 1 bước, ngay từ lúc lập phiếu. Không khai "Ngày đề nghị nhận kho" thì dùng tồn
    thật HIỆN TẠI như cũ (không có mốc để tính as-of)."""
    require_perm(user, "warehouse.request")
    source_type = payload.get("source_type")
    source_id = payload.get("source_id")
    if source_type and not source_id:
        raise DomainError("Đã chọn loại nguồn thì phải chọn cả lệnh cụ thể.")
    if source_type == "brew_order" and not db.get(BrewOrder, source_id):
        raise NotFoundError("Lệnh nấu không tồn tại.")
    if source_type == "batch_filter_order" and not db.get(BatchFilterOrder, source_id):
        raise NotFoundError("Lệnh lọc không tồn tại.")
    if source_type and source_type not in ("brew_order", "batch_filter_order"):
        raise DomainError(f"Loại nguồn '{source_type}' không hợp lệ.")
    lines_payload = payload.get("lines") or []
    if not lines_payload:
        raise DomainError("Đề nghị phải có ít nhất 1 dòng vật tư.")
    ts = payload.get("requested_receipt_date")
    # Mọi dòng của 1 phiếu MỚI TẠO luôn chia sẻ ĐÚNG 1 `ts` — cache dùng chung để tránh quét lại
    # StockMovement mỗi dòng (2026-10-01, audit hiệu năng, cùng lớp lỗi đã sửa ở list_requests/
    # fulfill_all_lines/fulfill_request_line).
    asof_cache: dict = {}
    for line in lines_payload:
        mat = db.get(Material, line["material_id"])
        if not mat:
            raise NotFoundError(f"Vật tư '{line['material_id']}' không tồn tại.")
        qty = float(line["quantity"])
        if qty <= 0:
            raise DomainError("Số lượng đề nghị phải > 0.")
        on_hand = (_stock_at_company_as_of(db, line["material_id"], ts, asof_cache) if ts is not None
                  else _stock_at_company(db, line["material_id"]))
        if qty > on_hand:
            when = f" tính đến ngày đề nghị nhận kho {ts:%d/%m/%Y %H:%M}" if ts is not None else " hiện có"
            raise DomainError(
                f"Số lượng đề nghị của '{mat.code}' ({qty} {line.get('uom', 'kg')}) vượt quá "
                f"tồn kho công ty{when} ({on_hand} {line.get('uom', 'kg')})."
            )
        if line.get("preferred_lot_id"):
            _lot(db, line["preferred_lot_id"])

    req = MaterialRequest(request_id=new_id(), request_code=f"DN-{utcnow():%Y%m%d}-{new_id()[:5].upper()}",
                          note=payload.get("note"), requested_by=user.username, requested_at=utcnow(),
                          requested_receipt_date=payload.get("requested_receipt_date"),
                          source_type=source_type, source_id=source_id)
    db.add(req)
    db.flush()
    lines = []
    for i, line in enumerate(lines_payload):
        ln = MaterialRequestLine(line_id=new_id(), request_id=req.request_id, seq=i,
                                 material_id=line["material_id"], quantity=float(line["quantity"]),
                                 uom=line.get("uom", "kg"), preferred_lot_id=line.get("preferred_lot_id"),
                                 status="pending")
        db.add(ln)
        lines.append(ln)
    record_audit(db, entity_type="material_request", entity_id=req.request_id, action="create",
                 actor=user, after={"lines": len(lines)})
    db.commit()
    for ln in lines:
        db.refresh(ln)
    return _request_dict(db, req, lines)


def list_requests(db: Session, status: str = None, limit: int = 500, offset: int = 0) -> list[dict]:
    """Phiếu kèm dòng, mới nhất trước. `status`: chỉ trả phiếu có ít nhất 1 dòng ở trạng thái
    đó (lọc SAU khi phân trang theo phiếu — số phiếu càng ngày càng nhiều nên có limit/offset,
    tối đa 2000, mặc định 500)."""
    limit = max(1, min(limit or 500, 2000))
    offset = max(0, offset or 0)
    headers = db.execute(select(MaterialRequest).order_by(MaterialRequest.requested_at.desc())
                         .limit(limit).offset(offset)).scalars().all()
    request_ids = [h.request_id for h in headers]
    # request_ids tối đa = `limit` (tới 2000) — sát trần 2100 tham số bind của SQL Server, gần
    # như không còn chỗ cho tham số khác trong câu lệnh — chia mẻ cho chắc (mirror
    # common.py::execute_in_chunks, memory item 18/DEPLOY-CONTRACT §2(H)).
    all_lines = execute_in_chunks(db, lambda chunk: select(MaterialRequestLine).where(
        MaterialRequestLine.request_id.in_(chunk)), request_ids, scalars=True)
    lines_by_request: dict[str, list] = {}
    for l in all_lines:
        lines_by_request.setdefault(l.request_id, []).append(l)
    included = []
    for h in headers:
        lines = lines_by_request.get(h.request_id, [])
        if status and not any(l.status == status for l in lines):
            continue
        included.append((h, lines))
    # Tính HÀNG LOẠT cho CẢ TRANG (chỉ các phiếu CÒN LẠI sau lọc status) 3 thứ trước đây mỗi
    # phiếu/dòng tự truy vấn riêng — root cause GET /warehouse/requests mất 26s/175 phiếu (audit
    # hiệu năng 2026-12-02, mes-dma.biahalong.com): "cache DÙNG CHUNG" cũ (as_of_cache, theo đúng
    # 1 giá trị requested_receipt_date trùng nhau) gần như vô dụng vì hầu như không phiếu nào
    # trùng NGUYÊN giờ-phút "Ngày đề nghị nhận kho" — _stock_at_company_as_of_bulk quét lịch sử
    # 1 LẦN cho CẢ TRANG (scoped theo đúng các vật tư liên quan), KHÔNG phụ thuộc có trùng ngày
    # hay không.
    stock_pairs: set = set()
    source_pairs: set = set()
    fulfilled_line_ids: list = []
    for h, lines in included:
        if h.source_type and h.source_id:
            source_pairs.add((h.source_type, h.source_id))
        if h.requested_receipt_date is not None:
            for l in lines:
                stock_pairs.add((l.material_id, h.requested_receipt_date))
        for l in lines:
            if l.status == "fulfilled":
                fulfilled_line_ids.append(l.line_id)
    stock_as_of_bulk = _stock_at_company_as_of_bulk(db, list(stock_pairs)) if stock_pairs else {}
    source_label_bulk: dict = {}
    # source_type chỉ có 2 giá trị hợp lệ (xem create_request) -> xử lý thẳng từng loại, không
    # cần nhóm (groupby) tổng quát.
    for source_type, model, pk, prefix in (("brew_order", BrewOrder, BrewOrder.brew_order_id, "Lệnh nấu "),
                                           ("batch_filter_order", BatchFilterOrder, BatchFilterOrder.order_id, "Lệnh lọc ")):
        ids = [sid for st, sid in source_pairs if st == source_type]
        if not ids:
            continue
        orders = {getattr(o, pk.key): o for o in execute_in_chunks(
            db, lambda chunk: select(model).where(pk.in_(chunk)), ids, scalars=True)}
        for sid in ids:
            order = orders.get(sid)
            source_label_bulk[(source_type, sid)] = f"{prefix}{order.order_code}" if order else None
    lot_codes_bulk: dict = {}
    if fulfilled_line_ids:
        mv_rows = execute_in_chunks(db, lambda chunk: select(
            StockMovement.request_line_id, StockMovement.lot_code, StockMovement.created_at).where(
            StockMovement.request_line_id.in_(chunk), StockMovement.movement_type == "transfer"),
            fulfilled_line_ids)
        for line_id, lot_code, created_at in sorted(mv_rows, key=lambda r: (r[0], r[2])):
            lot_codes_bulk.setdefault(line_id, []).append(lot_code)
    out = []
    for h, lines in included:
        out.append(_request_dict(db, h, lines, source_label_bulk=source_label_bulk,
                                 stock_as_of_bulk=stock_as_of_bulk, lot_codes_bulk=lot_codes_bulk))
    return out


def _get_request(db, request_id) -> MaterialRequest:
    req = db.get(MaterialRequest, request_id)
    if not req:
        raise NotFoundError("Đề nghị không tồn tại.")
    return req


def _get_request_line(db, request_id: str, line_id: str) -> MaterialRequestLine:
    line = db.get(MaterialRequestLine, line_id)
    if not line or line.request_id != request_id:
        raise NotFoundError("Dòng đề nghị không tồn tại.")
    return line


def cancel_request(db: Session, request_id: str, user: User) -> dict:
    """Hủy phiếu (soft-cancel, vẫn còn trong lịch sử) — chỉ khi CHƯA có dòng nào được duyệt.
    CHỈ bên đề nghị (`warehouse.request`, phân xưởng) mới được hủy — thủ kho công ty
    (`warehouse.issue`) là bên XUẤT theo đề nghị, không phải bên tạo, nên không được xóa phiếu
    (yêu cầu người dùng 2026-09-19: "thủ kho công ty là người xuất, không được xóa phiếu, xóa
    phiếu chỉ áp dụng cho bên đề nghị nhận thôi")."""
    require_perm(user, "warehouse.request")
    req = _get_request(db, request_id)
    lines = db.execute(
        select(MaterialRequestLine).where(MaterialRequestLine.request_id == request_id)
    ).scalars().all()
    if any(l.status == "fulfilled" for l in lines):
        raise DomainError(f"Phiếu {req.request_code} đã có dòng được duyệt, không thể hủy.")
    for l in lines:
        if l.status == "pending":
            l.status = "cancelled"
    record_audit(db, entity_type="material_request", entity_id=req.request_id, action="cancel", actor=user)
    db.commit()
    return _request_dict(db, req, lines)


def update_request(db: Session, request_id: str, payload: dict, user: User) -> dict:
    """Sửa phiếu đề nghị nhận kho — CHỈ người có quyền tạo đề nghị (`warehouse.request`, phía
    phân xưởng), không phải thủ kho công ty (yêu cầu người dùng 2026-09-14). Sửa được:
    - `requested_receipt_date` (ngày MUỐN nhận) — CHỈ khi phiếu CHƯA có dòng nào fulfilled (yêu
      cầu người dùng 2026-09-23: "nếu có ít nhất 1 vật tư đã được xuất thì không cho sửa ngày đề
      nghị nhận" — trước đây cho sửa bất kể, nhưng ngày này chính là `ts` hiệu lực đã ghi CỨNG
      vào StockMovement của các dòng đã xuất; sửa sau khi đã xuất sẽ làm header lệch khỏi chứng
      từ đã phát sinh thật, đúng lớp lỗi StockMovement "khai lùi ngày" đã rà soát/sửa trước đó).
      Không đổi `requested_at` (ngày lập phiếu).
    - Từng dòng qua `lines` ([{line_id, material_id?, quantity?}]) — CHỈ áp dụng cho dòng đang
      "pending"; dòng đã fulfilled/rejected/cancelled thì chặn (đã khóa, giữ đúng lịch sử đã
      xử lý). Chỉ sửa GIÁ TRỊ dòng đã có — thêm/xóa hẳn 1 dòng dùng riêng add_request_line/
      delete_request_line bên dưới (yêu cầu người dùng 2026-09-23: "cho tôi sửa số lượng, hoặc
      xóa hoặc thêm vật tư ... nếu vật tư đó chưa được xuất").

    Đổi `requested_receipt_date` mà KHÔNG đồng thời sửa `lines` (payload không có "lines", hoặc
    chỉ sửa 1 vài dòng) vẫn phải soát lại TẤT CẢ dòng đang "pending" SẴN CÓ của phiếu theo đúng
    ngày MỚI — trước đây chỉ soát dòng nào xuất hiện trong `payload["lines"]`, bỏ sót các dòng
    pending có sẵn không được nhắc tới trong lần sửa đó, nên có thể đổi ngày về SỚM HƠN khiến
    các dòng pending đó vượt tồn tại đúng ngày mới mà không hề bị chặn (lỗ hổng phát hiện
    2026-12-19, khi bàn tính năng admin_fix_request_receipt_date)."""
    require_perm(user, "warehouse.request")
    req = _get_request(db, request_id)
    if "requested_receipt_date" in payload:
        existing_lines = db.execute(select(MaterialRequestLine).where(
            MaterialRequestLine.request_id == request_id)).scalars().all()
        if any(l.status == "fulfilled" for l in existing_lines):
            raise DomainError("Phiếu đã có vật tư được xuất — không thể sửa ngày đề nghị nhận kho nữa.")
        new_ts = payload["requested_receipt_date"]
        edited_line_ids = {lu["line_id"] for lu in (payload.get("lines") or [])}
        date_asof_cache: dict = {}
        for l in existing_lines:
            if l.status != "pending" or l.line_id in edited_line_ids:
                continue  # không-pending: không có gì để soát; đang được sửa ở payload["lines"]: tự soát ở vòng lặp dưới với giá trị MỚI
            on_hand = (_stock_at_company_as_of(db, l.material_id, new_ts, date_asof_cache) if new_ts is not None
                      else _stock_at_company(db, l.material_id))
            if l.quantity > on_hand:
                mat = db.get(Material, l.material_id)
                when = f" tính đến ngày đề nghị nhận kho mới {new_ts:%d/%m/%Y %H:%M}" if new_ts is not None else " hiện có"
                raise DomainError(
                    f"Đổi ngày sẽ làm dòng '{mat.code if mat else l.material_id}' (vị trí {l.seq + 1}) "
                    f"vượt quá tồn kho công ty{when} ({on_hand} {l.uom}) — không thể sửa ngày.")
        req.requested_receipt_date = new_ts
    ts = req.requested_receipt_date
    # Cache dùng chung — xem create_request (2026-10-01, audit hiệu năng).
    asof_cache: dict = {}
    for line_upd in payload.get("lines") or []:
        line = _get_request_line(db, request_id, line_upd["line_id"])
        if line.status != "pending":
            raise DomainError(f"Dòng vật tư (vị trí {line.seq + 1}) đã ở trạng thái "
                              f"'{line.status}', không thể sửa.")
        new_material_id = line_upd.get("material_id") or line.material_id
        new_qty = line_upd.get("quantity") if line_upd.get("quantity") is not None else line.quantity
        mat = db.get(Material, new_material_id)
        if not mat:
            raise NotFoundError(f"Vật tư '{new_material_id}' không tồn tại.")
        if new_qty <= 0:
            raise DomainError("Số lượng đề nghị phải > 0.")
        # Cùng mốc "Ngày đề nghị nhận kho" (as-of) như create_request, xem _stock_at_company_
        # as_of — nếu sửa số lượng/ngày khiến vượt tồn tại đúng ngày đó thì chặn (yêu cầu người
        # dùng 2026-09-19).
        on_hand = (_stock_at_company_as_of(db, new_material_id, ts, asof_cache) if ts is not None
                  else _stock_at_company(db, new_material_id))
        if new_qty > on_hand:
            when = f" tính đến ngày đề nghị nhận kho {ts:%d/%m/%Y %H:%M}" if ts is not None else " hiện có"
            raise DomainError(
                f"Số lượng đề nghị của '{mat.code}' ({new_qty} {line.uom}) vượt quá tồn kho "
                f"công ty{when} ({on_hand} {line.uom})."
            )
        line.material_id = new_material_id
        line.quantity = new_qty
    lines = db.execute(select(MaterialRequestLine).where(
        MaterialRequestLine.request_id == request_id)).scalars().all()
    record_audit(db, entity_type="material_request", entity_id=req.request_id, action="update", actor=user,
                after={"requested_receipt_date": (req.requested_receipt_date.isoformat()
                                                  if req.requested_receipt_date else None),
                      "lines": [{"line_id": ln.line_id, "material_id": ln.material_id, "quantity": ln.quantity}
                                for ln in lines]})
    db.commit()
    return _request_dict(db, req, lines)


def add_request_line(db: Session, request_id: str, payload: dict, user: User) -> dict:
    """Thêm 1 dòng vật tư MỚI vào phiếu đề nghị đã có sẵn — CHỈ bên đề nghị (`warehouse.request`),
    dòng mới luôn bắt đầu "pending" giống lúc tạo phiếu (yêu cầu người dùng 2026-09-23: "sửa đề
    nghị nhận vật tư thì cho tôi sửa số lượng, hoặc xóa hoặc thêm vật tư ... nếu vật tư đó chưa
    được xuất" — trước đây `update_request` chỉ sửa được dòng đã có, không thêm được dòng mới).
    Cùng kiểm tra tồn kho công ty tại đúng "Ngày đề nghị nhận kho" (as-of) như create_request/
    update_request, và cùng gán `seq` tiếp theo (max seq hiện có + 1, không tái dùng seq đã xóa
    để không trùng "(dòng N)" với dòng cũ trong lịch sử/chứng từ đã ghi)."""
    require_perm(user, "warehouse.request")
    req = _get_request(db, request_id)
    material_id = payload.get("material_id")
    mat = db.get(Material, material_id)
    if not mat:
        raise NotFoundError(f"Vật tư '{material_id}' không tồn tại.")
    qty = payload.get("quantity")
    if not qty or qty <= 0:
        raise DomainError("Số lượng đề nghị phải > 0.")
    uom = payload.get("uom") or mat.uom
    ts = req.requested_receipt_date
    on_hand = _stock_at_company_as_of(db, material_id, ts) if ts is not None else _stock_at_company(db, material_id)
    if qty > on_hand:
        when = f" tính đến ngày đề nghị nhận kho {ts:%d/%m/%Y %H:%M}" if ts is not None else " hiện có"
        raise DomainError(
            f"Số lượng đề nghị của '{mat.code}' ({qty} {uom}) vượt quá tồn kho công ty{when} ({on_hand} {uom})."
        )
    if payload.get("preferred_lot_id"):
        _lot(db, payload["preferred_lot_id"])
    existing = db.execute(select(MaterialRequestLine).where(
        MaterialRequestLine.request_id == request_id)).scalars().all()
    next_seq = max([l.seq for l in existing], default=-1) + 1
    line = MaterialRequestLine(line_id=new_id(), request_id=request_id, seq=next_seq,
                               material_id=material_id, quantity=qty, uom=uom,
                               preferred_lot_id=payload.get("preferred_lot_id"), status="pending")
    db.add(line)
    record_audit(db, entity_type="material_request", entity_id=request_id, action="add_line",
                actor=user, after={"material_id": material_id, "quantity": qty, "uom": uom})
    db.commit()
    db.refresh(line)
    return _request_dict(db, req, existing + [line])


def delete_request_line(db: Session, request_id: str, line_id: str, user: User) -> dict:
    """Xóa hẳn 1 dòng vật tư CÒN "pending" khỏi phiếu đề nghị — CHỈ bên đề nghị
    (`warehouse.request`), CHỈ khi dòng CHƯA xử lý (chưa xuất/chưa từ chối) — dòng đã fulfilled/
    rejected/cancelled thì chặn, giữ đúng lịch sử đã xử lý (mirror update_request, yêu cầu người
    dùng 2026-09-23).

    LƯU Ý: dòng "pending" VẪN có thể bị StockMovement tham chiếu — dòng đã fulfill rồi ADMIN bấm
    "Hoàn tác" (undo_fulfill) quay về "pending" nhưng các StockMovement cũ vẫn giữ
    request_line_id. MSSQL enforce FK fk_stock_movement_request_line_id nên DELETE dòng sẽ vỡ 547
    (SQLite bỏ qua FK nên không lộ). Gỡ liên kết (set NULL) trên các movement đó trước khi xóa —
    KHÔNG xóa movement vì đó là chứng từ kho đã ghi nhận thật (sổ nhập/xuất phải giữ nguyên)."""
    require_perm(user, "warehouse.request")
    req = _get_request(db, request_id)
    line = _get_request_line(db, request_id, line_id)
    if line.status != "pending":
        raise DomainError(f"Dòng vật tư (vị trí {line.seq + 1}) đã ở trạng thái "
                          f"'{line.status}', không thể xóa.")
    record_audit(db, entity_type="material_request", entity_id=request_id, action="delete_line",
                actor=user, before={"material_id": line.material_id, "quantity": line.quantity})
    # Gỡ FK từ chứng từ kho cũ (nếu dòng từng fulfill rồi bị hoàn tác) + flush TRƯỚC khi xóa dòng.
    db.execute(update(StockMovement).where(
        StockMovement.request_line_id == line.line_id).values(request_line_id=None))
    db.flush()
    db.delete(line)
    db.commit()
    lines = db.execute(select(MaterialRequestLine).where(
        MaterialRequestLine.request_id == request_id)).scalars().all()
    return _request_dict(db, req, lines)


def _oldest_company_lot_candidates(db: Session, material_id: str, as_of=None, cache: dict = None) -> list:
    """Danh sách lô KHẢ DỤNG (không HOLD/SCRAPPED) tại Kho công ty của 1 vật tư, sắp cũ nhất
    trước — dùng chung cho `_is_oldest_company_lot`/`_oldest_company_lot_with_reserved`.

    `cache` (tùy chọn, dict do caller tự tạo/giữ) — mirror `_stock_at_company_as_of`: nhớ kết quả
    `lot_on_hand_as_of(db, as_of, "Kho công ty")` theo `as_of` để TÁI DÙNG giữa nhiều dòng/phiếu
    cùng mốc thời gian đó, thay vì quét lại TOÀN BỘ StockMovement mỗi dòng — 2026-10-01, audit
    hiệu năng: `fulfill_all_lines` gọi hàm này 1 lần/dòng (CỘNG DỒN với lần gọi trực tiếp
    `lot_on_hand_as_of` ngay trong vòng lặp của nó) dù mọi dòng trong CÙNG 1 phiếu luôn chia sẻ
    đúng 1 `as_of` — cùng lớp lỗi với `list_requests` đã sửa (gọi hàng trăm lần cho cùng 1 mốc).

    `as_of` (thường là `req.requested_receipt_date` khi phiếu khai lùi ngày) — nếu truyền, LOẠI
    HẲN các lô mà tồn dựng lại tính đến đúng ngày đó = 0 (`lot_on_hand_as_of`) khỏi danh sách so
    sánh, dù tồn HIỆN TẠI của lô đó > 0. Sửa bug thực tế (audit 2026-09-29, phiếu
    DN-20260918-CDC6C): lô `TD-KCT-09` đã dùng hết sạch tính đến ngày phiếu khai (8/9), nhưng
    sau đó có 1 giao dịch "Hoàn tác" (ngày 22/9) trả lại vài kg vào lô này khiến tồn HIỆN TẠI >
    0 trở lại — trước đây hàm này chỉ tra tồn hiện tại nên tưởng lô đó là "lô cũ nhất" phải ưu
    tiên, trong khi `fulfill_all_lines`/`fulfill_request_line` (đã tính đúng theo as_of) buộc
    phải bỏ qua nó và chọn lô mới hơn còn tồn tại đúng ngày khai — 2 nơi lệch nhau khiến dòng bị
    báo oan "khác FIFO", chặn "Duyệt cả phiếu" dù đó là lựa chọn ĐÚNG duy nhất khả dĩ.

    Lọc kho bằng PYTHON (`_asof_loc_matcher`) — xem lý do ở stock_on_hand (SỬA 2026-09-15)."""
    loc_matches = _asof_loc_matcher("Kho công ty")
    candidates = [l for l in db.execute(
        select(MaterialLot).where(MaterialLot.material_id == material_id, MaterialLot.quantity > 0,
                                  MaterialLot.status.in_([LotStatus.AVAILABLE.value, LotStatus.RELEASED.value]))
        # Tie-break bằng lot_id (luôn duy nhất, KHÁC lot_code có thể trùng giữa các năm/kho) khi
        # created_at trùng tuyệt đối — đảm bảo kết quả FIFO ổn định giữa các lần gọi, không phụ
        # thuộc thứ tự vật lý không xác định của DB (audit 2026-10-04).
        .order_by(MaterialLot.created_at, MaterialLot.lot_id)
    ).scalars().all() if loc_matches(l.location)]
    if as_of is not None:
        if cache is not None:
            if as_of not in cache:
                cache[as_of] = lot_on_hand_as_of(db, as_of, "Kho công ty")
            asof_rows = cache[as_of]
        else:
            asof_rows = lot_on_hand_as_of(db, as_of, "Kho công ty")
        asof_cap = {r["lot_id"]: r["quantity"] for r in asof_rows}
        candidates = [c for c in candidates if asof_cap.get(c.lot_id, 0.0) > 1e-9]
    return candidates


def _is_oldest_company_lot(db: Session, material_id: str, lot_id: str, as_of=None, cache: dict = None) -> bool:
    """Lô đang chọn có phải lô cũ nhất (FIFO) hiện có tại Kho công ty của vật tư đó hay
    không — gọi NGAY TRƯỚC LÚC transfer() để chụp lại (snapshot) vào
    MaterialRequestLine.fifo_ok; so sánh live SAU KHI đã xuất sẽ sai lệch vì lô cũ hơn có
    thể đã hết hoặc lô mới đã nhập thêm.

    Chỉ so sánh trong số lô KHẢ DỤNG (không tính lô đang HOLD/SCRAPPED) — lô cũ nhất tuyệt đối
    có thể đang chờ duyệt QC nên không thể chọn được; nếu vẫn tính lô đó vào danh sách so sánh,
    thủ kho chọn đúng lô khả dụng cũ nhất vẫn bị báo oan "vi phạm FIFO" dù không có lựa chọn nào
    khác. `as_of`/`cache` — xem `_oldest_company_lot_candidates`."""
    candidates = _oldest_company_lot_candidates(db, material_id, as_of, cache)
    return bool(candidates) and candidates[0].lot_id == lot_id


def is_oldest_workshop_lot(db: Session, material_id: str, lot_id: str) -> bool:
    """Lô đang chọn có phải lô cũ nhất (FIFO) hiện có tại Kho phân xưởng của vật tư đó hay
    không — mirror _is_oldest_company_lot (cùng loại trừ lô đang HOLD/SCRAPPED khỏi so sánh),
    dùng cho NVL dùng thật ở lô lọc/lô thành phẩm (pipeline "Mẻ sản xuất", xem
    BatchFilterLotMaterialUsage/BatchPackLotMaterialUsage.fifo_ok). Gọi NGAY TRƯỚC LÚC issue()
    trừ kho — so sánh live sau khi đã xuất sẽ sai lệch vì lô có thể đã hết.

    Lọc kho bằng PYTHON (`_asof_loc_matcher`) — xem lý do ở stock_on_hand (SỬA 2026-09-15)."""
    loc_matches = _asof_loc_matcher("Kho phân xưởng")
    candidates = [l for l in db.execute(
        select(MaterialLot).where(MaterialLot.material_id == material_id, MaterialLot.quantity > 0,
                                  MaterialLot.status.in_([LotStatus.AVAILABLE.value, LotStatus.RELEASED.value]))
        # Tie-break bằng lot_id — xem giải thích ở _oldest_company_lot_candidates (mirror).
        .order_by(MaterialLot.created_at, MaterialLot.lot_id)
    ).scalars().all() if loc_matches(l.location)]
    return bool(candidates) and candidates[0].lot_id == lot_id


def _oldest_company_lot_with_reserved(db: Session, material_id: str, reserved: dict, as_of=None,
                                      cache: dict = None) -> Optional[str]:
    """Mirror `_is_oldest_company_lot` nhưng coi phần đã "giữ chỗ" (`reserved`, lot_id -> số đã
    dùng bởi các lô ĐỨNG TRƯỚC trong CÙNG 1 lượt duyệt nhiều lô) là đã hết — trả về lot_id cũ
    nhất CÒN THỰC SỰ DÙNG ĐƯỢC sau khi trừ phần đó, dùng để so khớp FIFO cho pick thứ 2 trở đi
    (xem fulfill_request_line's `lots`). `as_of`/`cache` — xem `_oldest_company_lot_candidates`."""
    candidates = _oldest_company_lot_candidates(db, material_id, as_of, cache)
    for c in candidates:
        if c.quantity - reserved.get(c.lot_id, 0.0) > 1e-9:
            return c.lot_id
    return None


def _assert_request_order(db: Session, req: MaterialRequest) -> None:
    """Phiếu nào có "Ngày đề nghị nhận kho" SỚM HƠN phải được xử lý HẾT (mọi dòng đã fulfilled/
    rejected, không còn dòng pending) TRƯỚC — mirror dispense.py::_assert_dispensable áp dụng
    cho "Đề nghị nhận kho" (yêu cầu người dùng 2026-09-19: "duyệt cả phiếu hay duyệt từng vật tư
    ... thì phải dựa vào ngày đề nghị nhận, phiếu nào trước thì duyệt trước"), KHÔNG phân biệt
    vật tư (đúng như Cấp liệu không phân biệt — cả phiếu, không riêng dòng nào) — người dùng đã
    xác nhận phạm vi 2026-09-19.

    Áp dụng cho TẤT CẢ phiếu đang pending, không có mốc ân hạn/không hồi tố nào — yêu cầu người
    dùng 2026-09-19 sau khi cân nhắc rủi ro khóa cứng backlog phiếu nhập bù dữ liệu lịch sử vẫn
    còn pending: "Tính tất cả phiếu đang pending cho tôi, áp dụng toàn bộ." Hệ quả CHỦ ĐỘNG: nếu
    có phiếu cũ chưa xử lý xong, MỌI phiếu tạo sau đó (kể cả phiếu nghiệp vụ mới hôm nay) đều bị
    chặn cho tới khi phiếu cũ đó được xử lý (duyệt hết hoặc từ chối) — đây là hành vi ĐÚNG NHƯ Ý,
    không phải bug.

    Phiếu KHÔNG khai "Ngày đề nghị nhận kho" không tham gia thứ tự này (không có mốc để so
    sánh) — cả về phía bị chặn (không tự chặn ai) lẫn phía có thể chặn (không thể là "phiếu
    trước" của ai)."""
    if req.requested_receipt_date is None:
        return
    earlier_pending = db.execute(
        select(MaterialRequest.request_code, MaterialRequest.requested_receipt_date)
        .join(MaterialRequestLine, MaterialRequestLine.request_id == MaterialRequest.request_id)
        .where(MaterialRequest.request_id != req.request_id,
              MaterialRequest.requested_receipt_date.isnot(None),
              MaterialRequest.requested_receipt_date < req.requested_receipt_date,
              MaterialRequestLine.status == "pending")
        .order_by(MaterialRequest.requested_receipt_date.asc())
        .distinct()
    ).first()
    if earlier_pending:
        code, dt = earlier_pending
        raise DomainError(f"Phiếu {code} (ngày đề nghị nhận kho {dt:%d/%m/%Y %H:%M}) có ngày đề nghị "
                          "SỚM HƠN và còn dòng chưa xử lý xong — phải xử lý (duyệt/từ chối) phiếu đó trước.")


def fulfill_request_line(db: Session, request_id: str, line_id: str, user: User,
                         lot_id: str = None, quantity: float = None, lots: list[dict] = None,
                         location_to: str = "Kho phân xưởng", reason: str = None) -> dict:
    """Thủ kho công ty duyệt 1 dòng của phiếu: chuyển lô sang kho đích đã chọn (transfer,
    không phải issue — nguyên liệu vẫn được theo dõi trong hệ thống, chỉ đổi kho). Dùng
    `req.requested_receipt_date` (nếu có khai) làm `ts` hiệu lực — mirror approve_sang_ngang,
    xem MaterialRequest.requested_receipt_date.

    Hỗ trợ TÁCH 1 dòng thành NHIỀU lô qua `lots` ([{"lot_id":, "quantity":, "reason":?}], tổng
    phải bằng đúng `line.quantity` — all-or-nothing) khi lô cũ nhất không đủ nguyên số lượng,
    mirror dispense.py cho phép Cấp liệu tách nhiều lô — trước đây "Xuất dòng này" chỉ nhận
    đúng 1 lô/1 lần gọi, gọi lại lần 2 cho phần còn thiếu sẽ báo lỗi ngay (dòng đã "fulfilled")
    — yêu cầu người dùng 2026-09-19: "giống kiểu cấp liệu đó, bạn tự thêm dòng nguyên liệu cần
    lấy thêm theo fifo tiếp theo". Không truyền `lots` thì dùng `lot_id`/`quantity`/`reason` đơn
    lẻ như cũ (tương thích ngược, 1 lô).

    Lô nào KHÁC lô cũ nhất (FIFO) CÒN LẠI (sau khi trừ phần các lô ĐỨNG TRƯỚC trong cùng `lots`
    đã "lấy") thì bắt buộc `reason` riêng (mirror dispense.py::_plan_consume — yêu cầu người
    dùng 2026-09-18), lưu gộp lại vào line.reason (dòng lý do đầu tiên tìm thấy) để truy vết.

    Nếu `req.requested_receipt_date` bị khai LÙI ngày, MỖI lô chỉ định phải THẬT SỰ đã Nhập kho
    (còn tồn tại Kho công ty) tính đến ĐÚNG ngày đó — chặn CỨNG, không cho vượt bằng lý do (khác
    lệch FIFO ở trên: đây là bất khả thi vật lý, không phải lựa chọn nghiệp vụ) — bug thực tế đã
    gặp (yêu cầu người dùng 2026-09-18): trước đây chỉ tra `MaterialLot.quantity > 0` HIỆN TẠI,
    cho phép 1 lô Nhập kho ngày 7/9 bị gán vào giao dịch khai hiệu lực 3-5/9 (trước cả khi lô đó
    về kho) — mirror đúng cơ chế `as_of` dispense.py đã áp cho Cấp liệu.

    Kiểm tra TRƯỚC, xuất SAU (giống `_plan_consume`/`_execute_plan`) — nếu BẤT KỲ lô nào trong
    `lots` không hợp lệ (thiếu tồn/thiếu lý do FIFO) thì KHÔNG xuất lô nào cả, tránh xuất dở
    dang rồi mới báo lỗi phần còn lại.

    Chặn CỨNG nếu còn phiếu khác có "Ngày đề nghị nhận kho" SỚM HƠN mà chưa xử lý xong — xem
    `_assert_request_order` (yêu cầu người dùng 2026-09-19)."""
    require_perm(user, "warehouse.issue")
    req = _get_request(db, request_id)
    line = _get_request_line(db, request_id, line_id)
    if line.status != "pending":
        raise DomainError(f"Dòng vật tư này đã ở trạng thái '{line.status}', không thể xử lý lại.")
    _assert_request_order(db, req)
    picks = lots if lots else [{"lot_id": lot_id, "quantity": quantity, "reason": reason}]
    picks = [p for p in picks if p.get("lot_id") and float(p.get("quantity") or 0) > 0]
    if not picks:
        raise DomainError("Danh sách lô rỗng hoặc số lượng đều bằng 0.")
    total = round(sum(float(p["quantity"]) for p in picks), 4)
    if abs(total - line.quantity) > 1e-6:
        raise DomainError(f"Tổng số lượng các lô ({total}) phải bằng đúng số lượng đề nghị ({line.quantity}).")
    # Chặn SỚM + báo RÕ bằng tồn THẬT hiện tại (không phải tồn tính-đến-"Ngày đề nghị nhận
    # kho") — TRƯỚC cả bước hỏi "Lý do khác FIFO" bên dưới. Phiếu khai lùi ngày được TẠO hợp lệ
    # dựa theo tồn tại đúng ngày đó (create_request, yêu cầu người dùng 2026-09-19), nhưng nếu để
    # pending đủ lâu, tồn thật có thể đã bị CÁC PHIẾU KHÁC rút hết từ đó tới nay — khi đó bước
    # kiểm FIFO/as_of bên dưới vẫn "qua" (vì nó chỉ so với tồn tính-đến-ngày-đề-nghị), người dùng
    # phải nhập "Lý do" xong mới phát hiện `_transfer_lot` chặn vì tồn thật = 0, rất khó hiểu (bug
    # thực tế, yêu cầu người dùng 2026-12-02, phiếu DN-20261125-35E9A/2NP01). Kiểm TRƯỚC ở đây để
    # báo 1 lần, rõ ràng, đúng nguyên nhân.
    real_avail = _stock_at_company(db, line.material_id)
    if real_avail + 1e-6 < line.quantity:
        mat = db.get(Material, line.material_id)
        when = (f' (phiếu lập dựa theo tồn tính đến "Ngày đề nghị nhận kho" '
                f'{req.requested_receipt_date:%d/%m/%Y %H:%M})') if req.requested_receipt_date else ""
        raise DomainError(
            f"Không thể xuất: tồn Kho công ty THỰC TẾ hiện chỉ còn {round(real_avail, 4)} {line.uom} — không đủ "
            f"{line.quantity} {line.uom} đang đề nghị cho '{mat.code if mat else line.material_id}'{when}, nhiều "
            "khả năng do (các) phiếu khác đã xuất bớt vật tư này sau đó. Hãy \"Từ chối\" dòng này nếu không còn "
            "cần nữa, hoặc chờ nhập thêm tồn Kho công ty rồi thử lại.")
    ts = req.requested_receipt_date
    # 1 cache DÙNG CHUNG cho cả hàm — mọi pick của dòng này đều cùng 1 `ts`, nên
    # lot_on_hand_as_of chỉ cần quét lại StockMovement 1 LẦN (seed sẵn từ asof_cap bên dưới) thay
    # vì mỗi pick trong vòng lặp lại tự gọi riêng qua _oldest_company_lot_with_reserved (2026-10-01,
    # audit hiệu năng, cùng lớp lỗi đã sửa ở list_requests/fulfill_all_lines).
    asof_cache: dict = {}
    if ts is not None:
        asof_cache[ts] = lot_on_hand_as_of(db, ts, "Kho công ty")
    asof_cap = {r["lot_id"]: r["quantity"] for r in asof_cache[ts]} if ts is not None else None
    reserved: dict = {}
    plan = []   # [(lot_id, qty, reason, fifo_ok)]
    for p in picks:
        p_lot_id, qty = p["lot_id"], round(float(p["quantity"]), 4)
        p_reason = (p.get("reason") or "").strip() or None
        lot_row = db.get(MaterialLot, p_lot_id)
        if not lot_row:
            raise NotFoundError("Lô vật tư không tồn tại.")
        if asof_cap is not None:
            cap = asof_cap.get(p_lot_id, 0.0) - reserved.get(p_lot_id, 0.0)
            if cap + 1e-6 < qty:
                raise DomainError(f"Lô {lot_row.lot_code} chưa đủ tồn ở Kho công ty tính đến ngày "
                                  f"{ts:%d/%m/%Y} (ngày đề nghị nhận kho) — không được chọn.")
        fifo_ok = _oldest_company_lot_with_reserved(db, line.material_id, reserved, as_of=ts, cache=asof_cache) == p_lot_id
        if not fifo_ok and not p_reason:
            raise DomainError(f"Lô {lot_row.lot_code} không phải lô cũ nhất (FIFO) hiện có — bắt buộc nhập lý do chọn khác FIFO.")
        reserved[p_lot_id] = reserved.get(p_lot_id, 0.0) + qty
        plan.append((p_lot_id, qty, p_reason, fifo_ok))
    # Chốt NGUYÊN TỬ pending->fulfilled NGAY TRƯỚC khi xuất lô nào (rà soát 2026-12, lỗi #10
    # "ultrareview"): check "line.status" ở trên chỉ đọc thường (db.get), không khóa — 2 lần bấm
    # "Xuất dòng này" gần như đồng thời đều có thể qua được check đó rồi cùng xuất (chuyển kho dư).
    # with_for_update() KHÔNG khóa thật trên dialect SQL Server (xem _lock_lot/
    # _adjust_lot_quantity_atomic, lỗi #1) nên không dùng được — thay bằng 1 UPDATE nguyên tử
    # WHERE status='pending', kiểm rowcount: chỉ 1 trong N lần gọi "thắng", các lần còn lại
    # rowcount=0 -> chặn TRƯỚC khi gọi _transfer_lot.
    fulfilled_at = utcnow()
    claimed = db.execute(
        update(MaterialRequestLine)
        .where(MaterialRequestLine.line_id == line.line_id, MaterialRequestLine.status == "pending")
        .values(status="fulfilled", fulfilled_by=user.username, fulfilled_at=fulfilled_at)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        raise DomainError(f"Dòng vật tư này vừa được xử lý bởi 1 thao tác khác gần như đồng thời — thử tải lại.")
    line.status, line.fulfilled_by, line.fulfilled_at = "fulfilled", user.username, fulfilled_at
    results, overall_fifo_ok, combined_reason = [], True, None
    for p_lot_id, qty, p_reason, fifo_ok in plan:
        # commit=False (rà soát 2026-12, lỗi #7): trước đây mỗi lô tự commit ngay trong vòng lặp
        # trong khi line.status chỉ commit SAU KHI xong hết — lỗi giữa chừng (vd lô sau không đủ
        # tồn) để lại lô TRƯỚC đã chuyển+commit thật nhưng dòng vẫn kẹt "pending" mãi, dễ bị duyệt
        # lại/chuyển dư. Nay gộp mọi lô của dòng này + đổi trạng thái vào ĐÚNG 1 transaction,
        # commit 1 lần ở cuối hàm.
        result = _transfer_lot(db, p_lot_id, qty, location_to, user, mode="xuat_theo_de_nghi",
                               reason=f"Xuất theo đề nghị {req.request_code} (dòng {line.seq + 1})",
                               request_id=req.request_id, request_line_id=line.line_id,
                               ts=req.requested_receipt_date, commit=False)
        results.append(result)
        overall_fifo_ok = overall_fifo_ok and fifo_ok
        combined_reason = combined_reason or p_reason
    # line.status/fulfilled_by/fulfilled_at đã chốt nguyên tử ở trên (lỗi #10) — không gán lại.
    # Dùng lot_id TRẢ VỀ từ transfer() của LƯỢT CUỐI, không phải lot_id truyền vào — nếu quantity
    # < tồn của lô gốc, transfer() tách 1 lô mới mang đúng quantity đã xuất; lot_id gốc lúc này
    # vẫn còn nằm ở kho cũ với phần dư, không phải lô thực sự đã sang Kho phân xưởng. Danh sách
    # ĐẦY ĐỦ mọi lô đã dùng (nếu tách nhiều lô) lấy lại từ StockMovement qua _line_dict's
    # fulfilled_lot_codes, không lưu được hết vào 1 cột.
    line.fulfilled_lot_id = results[-1]["lot_id"]
    line.fulfilled_qty = line.quantity
    line.fifo_ok = overall_fifo_ok
    line.reason = combined_reason
    record_audit(db, entity_type="material_request_line", entity_id=line.line_id, action="fulfill",
                 actor=user, after={"lots": [{"lot_id": lid, "quantity": q} for lid, q, _, _ in plan],
                                    "quantity": line.quantity, "location_to": location_to, "reason": combined_reason})
    db.commit()
    return {"request_id": request_id, "line_id": line.line_id, "status": line.status,
            "lot_id": results[-1]["lot_id"], "quantity": line.quantity, "location": results[-1]["location"]}


def _min_lot_balance_between(db: Session, lot_id: str, since_ts, until_ts=None) -> float:
    """Tồn (as-of) THẤP NHẤT của `lot_id`, tại MỌI mốc SAU `since_ts` và KHÔNG QUÁ `until_ts`
    (mặc định `until_ts=None` = không giới hạn, tính tới hiện tại) — dùng để kiểm tra an toàn khi
    dời 1 giao dịch transfer từ mốc hiện tại VỀ `since_ts` (xem undo_fulfill_line,
    admin_fix_request_receipt_date): nếu tồn từng tụt xuống THẤP HƠN số lượng đang dời ở 1 mốc
    GIỮA `since_ts` và `until_ts` (rồi phục hồi nhờ nhập/chuyển thêm sau đó), dời ngày về đúng
    `since_ts` sẽ làm tồn as-of ở ĐÚNG mốc đó thành ÂM — đúng lớp lỗi "khai lùi ngày" đã phát
    hiện 2026-09-29 (audit 37 lượt hoàn tác dính lỗi tương tự, khác nguyên nhân gốc).

    Lấy mốc kiểm tra từ MỌI sự kiện làm thay đổi tồn của lô này trong khoảng (`since_ts`,
    `until_ts`]: StockMovement gắn trực tiếp `lot_id` (nhập/xuất/điều chỉnh/đổi vị trí nguyên
    dòng), lô này là NGUỒN của 1 lượt tách/gộp khác (GenealogyEdge split, tra qua
    StockMovement.movement_id của lượt đó — mirror _lot_balances_as_of), hoặc lô này bị cấp liệu
    vào mẻ Nấu (GenealogyEdge consume, mốc hiệu lực = batch.start_at, fallback event_time —
    mirror _nau_consume_as_of) — cộng thêm mốc `until_ts` (hoặc "bây giờ" nếu không giới hạn) để
    luôn kiểm tra cả tồn ở biên cuối.

    Gọi lại `_lot_balances_as_of` (dựng lại TOÀN BỘ sổ cái tới từng mốc) cho MỖI mốc ứng viên —
    chấp nhận đánh đổi hiệu năng lấy ĐÚNG, vì đây là thao tác ADMIN hiếm khi dùng (hoàn tác/sửa
    ngày 1 dòng đề nghị), không phải luồng chạy thường xuyên cần tối ưu như
    _lot_balances_as_of_bulk."""
    since_ts = _as_aware(since_ts)
    until_ts = _as_aware(until_ts) if until_ts is not None else utcnow()
    candidates = {since_ts, until_ts}
    sm_stmt = select(StockMovement.ts).where(StockMovement.lot_id == lot_id, StockMovement.ts > since_ts)
    if until_ts is not None:
        sm_stmt = sm_stmt.where(StockMovement.ts <= until_ts)
    for (ts,) in db.execute(sm_stmt):
        candidates.add(_as_aware(ts))
    split_movement_ids = [r[0] for r in db.execute(select(GenealogyEdge.movement_id).where(
        GenealogyEdge.from_id == lot_id, GenealogyEdge.relation == GenealogyRelation.SPLIT.value,
        GenealogyEdge.source_event == "transfer", GenealogyEdge.movement_id.isnot(None)))]
    if split_movement_ids:
        split_stmt = select(StockMovement.ts).where(
            StockMovement.movement_id.in_(split_movement_ids), StockMovement.ts > since_ts)
        if until_ts is not None:
            split_stmt = split_stmt.where(StockMovement.ts <= until_ts)
        for (ts,) in db.execute(split_stmt):
            candidates.add(_as_aware(ts))
    consume_edges = db.execute(select(GenealogyEdge).where(
        GenealogyEdge.from_id == lot_id, GenealogyEdge.to_type == "batch",
        GenealogyEdge.relation == GenealogyRelation.CONSUME.value)).scalars().all()
    if consume_edges:
        batch_ids = list({e.to_id for e in consume_edges})
        start_at_by_batch = dict(db.execute(select(
            BatchExecution.batch_id, BatchExecution.start_at).where(BatchExecution.batch_id.in_(batch_ids))).all())
        for e in consume_edges:
            effective = _as_aware(start_at_by_batch.get(e.to_id) or e.event_time)
            if since_ts < effective <= until_ts:
                candidates.add(effective)
    return min(_lot_balances_as_of(db, ts)[0].get(lot_id, 0.0) for ts in candidates)


def _min_lot_balance_since(db: Session, lot_id: str, since_ts) -> float:
    """Tồn (as-of) THẤP NHẤT của `lot_id` kể từ `since_ts` tới hiện tại — xem
    _min_lot_balance_between (trường hợp riêng, không giới hạn biên cuối)."""
    return _min_lot_balance_between(db, lot_id, since_ts)


def undo_fulfill_line(db: Session, request_id: str, line_id: str, user: User) -> dict:
    """Hoàn tác 1 dòng đã fulfilled: chuyển lô về lại Kho công ty + đưa dòng về `pending`.
    Cho phép ngay cả khi lô ĐÃ bị tiêu thụ (consume) một phần cho mẻ sản xuất — vì 1 khi đã
    GỘP CHUNG cùng mã lô ở kho đích (_transfer_lot: "không sinh mã lô mới khi tách/gộp, chỉ
    cộng dồn"), vật tư cùng mã lô coi như THAY THẾ LẪN NHAU HOÀN TOÀN (fungible); không cần biết
    CHÍNH XÁC phần "chưa dùng" thuộc lượt chuyển nào trong số nhiều lượt đã gộp vào cùng 1 dòng,
    chỉ cần lô hiện còn ĐỦ SỐ LƯỢNG để trả lại (tồn hiện tại >= mv.quantity) là an toàn — trước
    đây chặn TUYỆT ĐỐI hễ có BẤT KỲ cạnh consume nào trên lô, dù chỉ dùng 1 kg/300 kg (yêu cầu
    người dùng 2026-12-19, phát hiện qua case lô TONDAU_1NC05_011226/phiếu DN-20261218-853A6 bị
    chặn hoàn tác oan dù tồn thật vẫn còn dư nhiều hơn cả số đang hoàn tác).

    Có 2 lớp kiểm tra (xem vòng lặp validate bên dưới):
    1. Tồn HIỆN TẠI của lô >= số lượng đang hoàn tác — nếu không đủ, từ chối ngay (không đủ vật
       tư thật để trả lại, bất kể ai đã dùng bao nhiêu).
    2. Tồn as-of THẤP NHẤT kể từ `mv.ts` (mốc backdate của giao dịch hoàn tác) tới bây giờ cũng
       phải >= số lượng đang hoàn tác (`_min_lot_balance_since`) — vì hoàn tác backdate về đúng
       `mv.ts` (để cặp xuất/hoàn trả triệt tiêu nhau khi dựng lại tồn as-of, xem comment ở
       `_transfer_lot(..., ts=mv.ts, ...)` bên dưới) sẽ trừ lùi tồn tại MỌI mốc TỪ `mv.ts` trở
       đi — nếu tồn từng tụt xuống thấp hơn số đang hoàn tác ở 1 mốc giữa chừng rồi mới phục hồi
       (nhập/chuyển thêm sau đó), hoàn tác sẽ làm tồn as-of ở đúng mốc đó thành ÂM, dù tồn HIỆN
       TẠI vẫn đủ — đúng lớp lỗi "khai lùi ngày" đã phát hiện 2026-09-29.

    Xuất theo đề nghị coi như khóa lại sau khi fulfilled, chỉ ADMIN mới hoàn tác được (mirror
    đúng quy ước đã áp dụng cho hoàn tác Điều chuyển/Xuất sang ngang — xem
    undo_transfer_px_request/undo_sang_ngang), không phải thủ kho thường (warehouse.issue) như
    lúc fulfill.

    Hoàn tác TỪNG LÔ đã thực sự dùng (tra qua StockMovement.request_line_id, xem
    fulfill_all_lines) — không chỉ mỗi line.fulfilled_lot_id/fulfilled_qty (bản cũ, chỉ đúng
    khi dòng dùng ĐÚNG 1 lô) — từ khi fulfill_all_lines hỗ trợ tách 1 dòng thành NHIỀU lô theo
    FIFO (2026-09-18), hoàn tác kiểu cũ sẽ trừ nhầm toàn bộ số lượng vào MỘT lô (lô cuối) thay
    vì trả đúng từng phần về đúng từng lô đã lấy."""
    require_role(user, Role.ADMIN)
    req = _get_request(db, request_id)
    line = _get_request_line(db, request_id, line_id)
    if line.status != "fulfilled":
        raise DomainError(f"Dòng này đang ở trạng thái '{line.status}', không phải 'fulfilled' để hoàn tác.")
    moves = db.execute(select(StockMovement).where(
        StockMovement.request_line_id == line.line_id, StockMovement.movement_type == "transfer",
    ).order_by(StockMovement.created_at)).scalars().all()
    if not moves:
        raise DomainError("Không tìm thấy giao dịch xuất nào cho dòng này để hoàn tác.")
    for mv in moves:
        if mv.reversed:
            continue
        lot = db.get(MaterialLot, mv.lot_id)
        current_qty = lot.quantity if lot else 0.0
        if current_qty < mv.quantity - 1e-6:
            raise DomainError(f"Lô {mv.lot_code} hiện chỉ còn {current_qty} {mv.uom} (đã dùng bớt cho "
                              f"mẻ sản xuất/chuyển đi nơi khác), không đủ {mv.quantity} {mv.uom} để hoàn tác.")
        min_balance = _min_lot_balance_since(db, mv.lot_id, mv.ts)
        if min_balance < mv.quantity - 1e-6:
            raise DomainError(f"Lô {mv.lot_code} từng tụt xuống còn {min_balance} {mv.uom} ở 1 thời điểm "
                              f"sau khi xuất (trước khi được nhập/chuyển thêm về sau), thấp hơn "
                              f"{mv.quantity} {mv.uom} cần hoàn tác — hoàn tác sẽ làm tồn kho tại đúng "
                              f"thời điểm đó bị âm, không thể hoàn tác.")
    for mv in moves:
        # Bỏ qua giao dịch ĐÃ hoàn tác trước đó (mv.reversed) — trước đây hàm này không bao giờ
        # đánh dấu lại `reversed` sau khi hoàn tác xong, nên 1 dòng từng được hoàn tác RỒI fulfill
        # lại (VD tách FIFO nhiều lô, hoàn 1 lô rồi fulfill lại bằng lô khác) sẽ khiến lần hoàn
        # tác SAU cố hoàn LẠI cả giao dịch đã hoàn xong — lô gốc lúc đó có thể đã bị dùng tiếp cho
        # NHIỀU phiếu khác (tồn giảm theo FIFO bình thường), gây lỗi "Số lượng chuyển không hợp lệ"
        # dù thực ra không có gì sai, chỉ là xử lý lại đúng giao dịch 1 lần nữa (bug thực tế phát
        # hiện 2026-10-04, phiếu DN-20260918-6F2EF/2NP10 — Cacl2 Phần Lan).
        if mv.reversed:
            continue
        # ts=mv.ts (KHÔNG mặc định "bây giờ"): giao dịch xuất gốc thường đã lùi ngày theo
        # "Ngày đề nghị nhận kho" — nếu hoàn tác không lùi theo ĐÚNG ngày đó, cặp xuất/hoàn trả
        # sẽ KHÔNG triệt tiêu nhau khi dựng lại tồn as-of cho các mốc GIỮA 2 ngày đó (xuất bị
        # tính, hoàn trả thì không, vì ts hoàn trả rơi SAU mốc đang xét) — khiến các phiếu khác
        # khai lùi ngày vào đúng khung đó bị báo THIẾU TỒN OAN dù giao dịch xuất ban đầu đã bị
        # hoàn tác/từ chối từ lâu (bug thực tế phát hiện 2026-09-29, audit 37 lượt hoàn tác trên
        # production — TẤT CẢ đều dính, ảnh hưởng 12 dòng đang chờ xử lý ở 8 phiếu khác nhau).
        # commit=False (rà soát 2026-12, lỗi #7) — mirror fulfill_request_line: gộp mọi lô hoàn
        # tác của dòng này + đổi trạng thái dòng vào đúng 1 transaction, commit 1 lần ở cuối hàm.
        _transfer_lot(db, mv.lot_id, mv.quantity, "Kho công ty", user, mode="dieu_chuyen",
                     reason=f"Hoàn tác xuất theo đề nghị {req.request_code} (dòng {line.seq + 1})", ts=mv.ts,
                     reversal_of=mv.movement_id, commit=False)
        mv.reversed = True
    line.status = "pending"
    line.fulfilled_lot_id = None
    line.fulfilled_qty = None
    line.fulfilled_by = None
    line.fulfilled_at = None
    line.fifo_ok = None
    line.reason = None
    record_audit(db, entity_type="material_request_line", entity_id=line.line_id, action="undo_fulfill", actor=user)
    db.commit()
    return _line_dict(db, line, req.requested_receipt_date)


def admin_fix_request_receipt_date(db: Session, request_id: str, new_date, user: User) -> dict:
    """ADMIN sửa "Ngày đề nghị nhận kho" của 1 phiếu NGAY CẢ KHI đã có dòng fulfilled —
    update_request (dành cho người tạo đề nghị) chặn tuyệt đối việc này, vì sửa ngày sau khi đã
    xuất sẽ làm header lệch khỏi `StockMovement.ts` đã ghi cứng cho các dòng đó. Hàm này tự động
    hóa đúng quy trình kiểm tra + sửa tay qua SQL đã làm nhiều lần trước đây cho cùng 1 lớp lỗi
    "ACE nhập nhầm ngày đề nghị nhận kho, muộn hơn thời điểm vật tư thực tế đã dùng" (xem
    scripts/fix_2026-00052_backdated_transfers.sql, fix_2np04_2np10_backdated_transfers.sql,
    fix_dn_20261027_0f5ab_backdated_date.sql — yêu cầu người dùng 2026-12-19).

    Chỉ sửa khi TẤT CẢ kiểm tra dưới đây đều đạt — có dù chỉ 1 dòng/1 giao dịch không đạt thì từ
    chối TOÀN BỘ, không sửa gì cả (không sửa nửa chừng):
    1. Dòng CÒN pending: tồn tại Kho công ty của vật tư đó TÍNH ĐẾN ngày MỚI
       (_stock_at_company_as_of) phải vẫn đủ cho số lượng đang đề nghị — mirror đúng kiểm tra
       update_request đã có cho trường hợp tất cả còn pending, áp dụng cho MỌI dòng pending sẵn
       có (không chỉ dòng được sửa).
    2. Dòng ĐÃ fulfilled: với mỗi giao dịch transfer còn hiệu lực (chưa reversed, không phải bản
       hoàn tác của giao dịch khác) —
       - LÙI ngày sớm hơn (new < cũ): lô NGUỒN tại Kho công ty (cùng lot_year+lot_code+
         material_id, không phải lô ở Kho phân xưởng) phải có tồn >= số lượng đã xuất, tại MỌI
         thời điểm giữa ngày mới và ngày cũ (_min_lot_balance_between) — nếu không, đổi ngày sẽ
         làm tồn kho công ty ở 1 mốc giữa đường thành ÂM.
       - ĐẨY ngày muộn hơn (new > cũ): ngược lại, kiểm tra lô ĐÍCH tại Kho phân xưởng (mv.lot_id)
         có tồn >= số lượng đã nhận tại MỌI thời điểm giữa ngày cũ và ngày mới — nếu không, đổi
         ngày sẽ làm tồn kho phân xưởng ở 1 mốc giữa đường thành ÂM (vật tư đã bị dùng tiếp
         trước khi "coi như" mới về kho theo ngày mới).

    Sửa `ts` của TẤT CẢ giao dịch transfer liên quan CÙNG LÚC với `requested_receipt_date`, trong
    1 transaction — để header và sổ cái luôn khớp nhau, không bao giờ để 1 bên đã sửa còn bên kia
    chưa (đúng lớp lỗi "khai lùi ngày" nếu chỉ sửa header mà quên sổ cái, hoặc ngược lại)."""
    require_role(user, Role.ADMIN)
    req = _get_request(db, request_id)
    if req.requested_receipt_date is None:
        raise DomainError("Phiếu chưa có 'Ngày đề nghị nhận kho' để sửa.")
    new_ts = _as_aware(new_date)
    old_ts = _as_aware(req.requested_receipt_date)
    if new_ts == old_ts:
        raise DomainError("Ngày mới trùng ngày hiện tại, không có gì để sửa.")
    window_start, window_end = (new_ts, old_ts) if new_ts < old_ts else (old_ts, new_ts)
    lines = db.execute(select(MaterialRequestLine).where(
        MaterialRequestLine.request_id == request_id)).scalars().all()

    # 1) Dòng còn pending — soát lại tồn công ty TẠI ngày mới (mọi dòng, không chỉ dòng nào đó).
    asof_cache: dict = {}
    for line in lines:
        if line.status != "pending":
            continue
        on_hand = _stock_at_company_as_of(db, line.material_id, new_ts, asof_cache)
        if line.quantity > on_hand:
            mat = db.get(Material, line.material_id)
            raise DomainError(
                f"Dòng '{mat.code if mat else line.material_id}' (vị trí {line.seq + 1}, đang pending) "
                f"cần {line.quantity} {line.uom}, nhưng tồn kho công ty tính đến ngày mới "
                f"({new_ts:%d/%m/%Y %H:%M}) chỉ còn {on_hand} {line.uom} — không thể sửa ngày.")

    # 2) Dòng đã fulfilled — soát từng giao dịch transfer còn hiệu lực.
    line_ids = [l.line_id for l in lines]
    moves = (db.execute(select(StockMovement).where(
        StockMovement.request_line_id.in_(line_ids), StockMovement.movement_type == "transfer",
        StockMovement.mode == "xuat_theo_de_nghi", StockMovement.reversed == False,
        StockMovement.reversal_of.is_(None),
    )).scalars().all() if line_ids else [])

    for mv in moves:
        if new_ts < old_ts:
            dest_lot = db.get(MaterialLot, mv.lot_id)
            if dest_lot is None:
                raise DomainError(f"Không tìm thấy lô đích của giao dịch (lô {mv.lot_code}) — dừng lại, không sửa.")
            candidate_lots = db.execute(select(MaterialLot).where(
                MaterialLot.lot_year == dest_lot.lot_year, MaterialLot.lot_code == mv.lot_code,
                MaterialLot.material_id == mv.material_id)).scalars().all()
            source_lot = next((l for l in candidate_lots if not _is_workshop_location(l.location)), None)
            if source_lot is None:
                raise DomainError(f"Không tìm thấy lô nguồn tại Kho công ty của lô {mv.lot_code} — "
                                  "không thể xác nhận an toàn, dừng lại, không sửa.")
            min_balance = _min_lot_balance_between(db, source_lot.lot_id, window_start, window_end)
            if min_balance < mv.quantity - 1e-6:
                raise DomainError(
                    f"Lô {mv.lot_code} (nguồn, Kho công ty) chỉ còn {min_balance} {mv.uom} ở 1 thời điểm "
                    f"giữa ngày mới và ngày cũ, thấp hơn {mv.quantity} {mv.uom} đã xuất cho dòng này — "
                    "sửa ngày sẽ làm tồn kho công ty tại thời điểm đó bị âm, không thể sửa.")
        else:
            min_balance = _min_lot_balance_between(db, mv.lot_id, window_start, window_end)
            if min_balance < mv.quantity - 1e-6:
                raise DomainError(
                    f"Lô {mv.lot_code} (đích, Kho phân xưởng) chỉ còn {min_balance} {mv.uom} ở 1 thời "
                    f"điểm giữa ngày cũ và ngày mới, thấp hơn {mv.quantity} {mv.uom} đã nhận cho dòng "
                    "này — sửa ngày sẽ làm tồn kho phân xưởng tại thời điểm đó bị âm, không thể sửa.")

    # Mọi kiểm tra đều đạt — thực sự sửa, cùng 1 transaction.
    for mv in moves:
        mv.ts = new_ts
    req.requested_receipt_date = new_ts
    record_audit(db, entity_type="material_request", entity_id=req.request_id, action="admin_fix_receipt_date",
                actor=user, after={"old_date": old_ts.isoformat(), "new_date": new_ts.isoformat(),
                                   "movements_fixed": [m.movement_id for m in moves]})
    db.commit()
    return _request_dict(db, req, lines)


def fulfill_all_lines(db: Session, request_id: str, user: User,
                      location_to: str = "Kho phân xưởng", reasons: dict = None) -> dict:
    """Duyệt cả phiếu 1 lần: với mỗi dòng đang pending, tự chọn lô — ưu tiên lô đã chọn khi đề
    nghị (preferred_lot_id) nếu MỘT MÌNH nó đủ số lượng và không đang HOLD; nếu không, LẤY XUYÊN
    SUỐT NHIỀU LÔ theo FIFO (mirror dispense.py::_plan_consume dùng cho Cấp liệu — yêu cầu người
    dùng 2026-09-18): lấy hết lô cũ nhất trước, còn thiếu bao nhiêu lấy tiếp lô cũ kế tiếp, có
    thể tách 1 dòng thành NHIỀU lượt transfer (nhiều StockMovement cùng request_line_id, xem
    _line_dict's fulfilled_lot_codes) — thay vì chỉ chấp nhận đúng 1 lô đủ NGUYÊN cả số lượng
    như bản cũ.
    BUG cũ đã sửa: bản cũ lọc `MaterialLot.quantity >= line.quantity` trước khi tìm lô cũ nhất —
    nếu lô THẬT SỰ cũ nhất còn hàng nhưng không đủ 1 mình, nó bị loại thẳng khỏi so sánh, hệ
    thống nhảy sang lô mới hơn (dù vẫn còn đủ lô cũ hơn nếu cộng dồn) rồi tự gắn cờ "sai FIFO"
    (_is_oldest_company_lot so sánh KHÔNG lọc theo số lượng) nhưng vẫn cứ xuất — phát hiện lúc
    rà soát 2026-09-18 (nhiều phiếu cùng cần 1 vật tư, lô cũ nhất cạn dần qua từng phiếu).
    Dòng nào tổng tồn CỘNG DỒN mọi lô vẫn không đủ (hoặc không còn lô nào ngoài HOLD) mới bị bỏ
    qua để xử lý thủ công. Dùng `req.requested_receipt_date` (nếu có khai) làm `ts` hiệu lực cho
    mọi dòng, mirror fulfill_request_line.

    `reasons` ({line_id: lý do}) — dòng nào rơi vào nhánh preferred_lot_id KHÁC lô cũ nhất
    (fifo_ok sẽ là False) mà KHÔNG có lý do tương ứng trong `reasons` thì bị BỎ QUA (thêm vào
    `skipped`, không chặn các dòng khác) — bắt buộc thủ kho duyệt riêng dòng đó qua "Xuất dòng
    này" (nhập lý do ở đó) thay vì để "Duyệt cả phiếu" âm thầm xuất sai FIFO mà không giải thích
    (yêu cầu người dùng 2026-09-18).

    Nếu `req.requested_receipt_date` bị khai LÙI ngày, mỗi lô ứng viên chỉ được tính tối đa bằng
    tồn dựng lại tính đến ĐÚNG ngày đó ở Kho công ty (KHÔNG phải tồn thật hiện tại) — chặn CỨNG,
    không có đường vòng bằng lý do, mirror `fulfill_request_line`/`dispense.py::_plan_consume`.
    Bug thực tế đã gặp (yêu cầu người dùng 2026-09-18): trước đây chọn theo `MaterialLot.quantity
    > 0` HIỆN TẠI, nên khi lô cũ nhất thật (đúng khung ngày) đã bị các phiếu khác rút cạn trước,
    hệ thống lặng lẽ nhảy sang lô MỚI HƠN — dù lô đó còn chưa Nhập kho tính đến ngày đang khai.

    Chặn CỨNG nếu còn phiếu khác có "Ngày đề nghị nhận kho" SỚM HƠN mà chưa xử lý xong — xem
    `_assert_request_order` (yêu cầu người dùng 2026-09-19)."""
    require_perm(user, "warehouse.issue")
    reasons = reasons or {}
    req = _get_request(db, request_id)
    _assert_request_order(db, req)
    ts = req.requested_receipt_date
    lines = db.execute(
        select(MaterialRequestLine).where(MaterialRequestLine.request_id == request_id,
                                          MaterialRequestLine.status == "pending")
        .order_by(MaterialRequestLine.seq)
    ).scalars().all()
    # Mọi dòng của phiếu này luôn chia sẻ ĐÚNG 1 `ts` (req.requested_receipt_date) — dùng 1 cache
    # DÙNG CHUNG cho cả vòng lặp để lot_on_hand_as_of chỉ quét lại StockMovement 1 LẦN cho cả
    # phiếu thay vì mỗi dòng 1 lần (2026-10-01, audit hiệu năng, cùng lớp lỗi đã sửa ở list_requests).
    asof_cache: dict = {}
    materials_by_id = {m.material_id: m for m in db.execute(
        select(Material).where(Material.material_id.in_({l.material_id for l in lines}))
    ).scalars().all()}
    fulfilled, skipped = [], []
    for line in lines:
        all_avail = [c for c in db.execute(
            select(MaterialLot).where(MaterialLot.material_id == line.material_id,
                                      MaterialLot.quantity > 0,
                                      MaterialLot.status.in_([LotStatus.AVAILABLE.value, LotStatus.RELEASED.value]))
            # Tie-break bằng lot_id — xem giải thích ở _oldest_company_lot_candidates (mirror).
            .order_by(MaterialLot.created_at, MaterialLot.lot_id)
        ).scalars().all() if not _is_workshop_location(c.location)]
        if ts is not None:
            if ts not in asof_cache:
                asof_cache[ts] = lot_on_hand_as_of(db, ts, "Kho công ty")
            asof_cap = {r["lot_id"]: r["quantity"] for r in asof_cache[ts]}
        else:
            asof_cap = None
        avail_qty = ((lambda c: min(c.quantity, asof_cap.get(c.lot_id, 0.0))) if asof_cap is not None
                    else (lambda c: c.quantity))
        preferred = (next((c for c in all_avail if c.lot_id == line.preferred_lot_id), None)
                    if line.preferred_lot_id else None)
        if preferred and avail_qty(preferred) >= line.quantity - 1e-6:
            plan = [(preferred, line.quantity)]
        else:
            plan, remaining = [], round(line.quantity, 4)
            for c in all_avail:
                if remaining <= 1e-9:
                    break
                take = min(remaining, avail_qty(c))
                if take <= 0:
                    continue
                plan.append((c, take))
                remaining = round(remaining - take, 4)
            if remaining > 1e-6:
                plan = []
        if not plan:
            # Nêu RÕ số liệu thật (capped_avail đã tự loại lô đang HOLD/chờ QC lẫn phần vượt as_of)
            # thay vì câu chung chung cũ — mirror cách diễn đạt mới ở fulfill_request_line (yêu cầu
            # người dùng 2026-12-02: phát hiện qua phiếu DN-20261125-35E9A/2NP01, tồn tính-đến-
            # "Ngày đề nghị nhận kho" vẫn đủ nhưng tồn THẬT đã bị phiếu khác rút hết từ đó tới nay).
            mat = materials_by_id.get(line.material_id)
            capped_avail = round(sum(avail_qty(c) for c in all_avail), 4)
            skipped.append({"line_id": line.line_id, "material_id": line.material_id,
                            "material_code": mat.code if mat else None, "material_name": mat.name if mat else None,
                            "reason": (f"Không đủ tồn: Kho công ty hiện chỉ có {capped_avail} {line.uom} khả dụng "
                                      f"(đã loại lô đang chờ duyệt QC/vượt tồn tính đến ngày đề nghị) — thiếu "
                                      f"{round(line.quantity - capped_avail, 4)} {line.uom} so với đề nghị "
                                      f"({line.quantity} {line.uom}). Hãy \"Từ chối\" dòng này nếu không còn cần "
                                      "nữa, hoặc chờ nhập thêm tồn Kho công ty rồi thử lại.")})
            continue
        # Lấy oldest-first xuyên suốt nên lô ĐẦU trong plan luôn là lô cũ nhất khả dụng TÍNH ĐẾN
        # ĐÚNG `ts` — phải truyền as_of=ts cho _is_oldest_company_lot để dùng CHUNG tiêu chí lọc
        # (bỏ lô đã hết tính đến ts dù tồn HIỆN TẠI > 0) với plan ở trên, nếu không 2 nơi lệch
        # nhau sẽ báo oan "khác FIFO" cho đúng lô plan vừa chọn (bug thực tế, audit 2026-09-29,
        # phiếu DN-20260918-CDC6C — xem docstring _oldest_company_lot_candidates) — nhờ vậy
        # fifo_ok LUÔN true ở nhánh nhiều lô; chỉ có thể false ở nhánh preferred_lot_id nếu người
        # tạo phiếu CỐ Ý chọn khác lô cũ nhất lúc đề nghị (giữ nguyên hành vi cũ cho nhánh này).
        fifo_ok = _is_oldest_company_lot(db, line.material_id, plan[0][0].lot_id, as_of=ts, cache=asof_cache)
        line_reason = (reasons.get(line.line_id) or "").strip() or None
        if not fifo_ok and not line_reason:
            mat = materials_by_id.get(line.material_id)
            skipped.append({"line_id": line.line_id, "material_id": line.material_id,
                            "material_code": mat.code if mat else None, "material_name": mat.name if mat else None,
                            "reason": "Lô ưu tiên khác lô cũ nhất (FIFO) — thiếu lý do, cần duyệt riêng dòng này "
                                     "qua \"Xuất dòng này\" kèm lý do."})
            continue
        result = None
        for lot, take in plan:
            # commit=False (rà soát 2026-12, lỗi #7) — mirror fulfill_request_line: 1 dòng có thể
            # tách nhiều lô FIFO, gộp mọi lô + đổi trạng thái dòng vào đúng 1 transaction, commit
            # 1 lần ở cuối (dòng dưới) — tầng NGOÀI (lặp qua nhiều DÒNG) vẫn tự commit riêng mỗi
            # dòng như cũ, không đổi.
            result = _transfer_lot(db, lot.lot_id, take, location_to, user, mode="xuat_theo_de_nghi",
                                   reason=f"Xuất theo đề nghị {req.request_code} (dòng {line.seq + 1}, duyệt cả phiếu)",
                                   request_id=req.request_id, request_line_id=line.line_id,
                                   ts=req.requested_receipt_date, commit=False)
        line.status = "fulfilled"
        # Dùng lot_id TRẢ VỀ từ transfer() của LƯỢT CUỐI (có thể là lô tách/gộp) — mirror
        # fulfill_request_line; danh sách ĐẦY ĐỦ mọi lô đã dùng (nếu tách nhiều lô) lấy lại từ
        # StockMovement qua _line_dict's fulfilled_lot_codes, không lưu được hết vào 1 cột.
        line.fulfilled_lot_id = result["lot_id"]
        line.fulfilled_qty = line.quantity
        line.fulfilled_by = user.username
        line.fulfilled_at = utcnow()
        line.fifo_ok = fifo_ok
        line.reason = line_reason
        record_audit(db, entity_type="material_request_line", entity_id=line.line_id, action="fulfill",
                     actor=user, after={"lots": [{"lot_id": lot.lot_id, "quantity": take} for lot, take in plan],
                                        "quantity": line.quantity, "location_to": location_to, "reason": line_reason})
        db.commit()
        fulfilled.append({"line_id": line.line_id, "material_id": line.material_id,
                          "lot_id": result["lot_id"], "quantity": line.quantity, "location": result["location"]})
    return {"request_id": request_id, "fulfilled": fulfilled, "skipped": skipped}


def reject_request_line(db: Session, request_id: str, line_id: str, reason: str, user: User) -> dict:
    require_perm(user, "warehouse.issue")
    req = _get_request(db, request_id)
    line = _get_request_line(db, request_id, line_id)
    if line.status != "pending":
        raise DomainError(f"Dòng vật tư này đã ở trạng thái '{line.status}', không thể xử lý lại.")
    line.status = "rejected"
    line.reason = reason
    record_audit(db, entity_type="material_request_line", entity_id=line.line_id, action="reject",
                 actor=user, reason=reason)
    db.commit()
    db.refresh(line)
    return _line_dict(db, line, req.requested_receipt_date)


# ---- Điều chuyển phân xưởng → công ty / trả nhà cung cấp / hoàn xuất tự do / lịch sử ----

# ---- Điều chuyển kho công ty, chiều 1: Kho phân xưởng → Kho công ty (duyệt trước khi chuyển) ----
# Thủ kho phân xưởng tạo đề nghị (CHƯA động tồn kho) → Thủ kho công ty duyệt thì lệnh MỚI THỰC
# SỰ gọi transfer() dịch chuyển lô. Sau khi đã duyệt, chỉ ADMIN mới "Hoàn tác" được.

def _transfer_px_request_dict(req: TransferPxRequest) -> dict:
    return {"request_id": req.request_id, "request_code": req.request_code, "lot_id": req.lot_id,
            "quantity": req.quantity, "uom": req.uom, "reason": req.reason, "status": req.status,
            "movement_id": req.movement_id, "requested_transfer_date": req.requested_transfer_date,
            "reversed": req.reversed,
            "created_by": req.created_by, "created_at": req.created_at,
            "approved_by": req.approved_by, "approved_at": req.approved_at,
            "rejected_by": req.rejected_by, "rejected_at": req.rejected_at,
            "reject_reason": req.reject_reason,
            # can_edit: không cần điều kiện QC như chiều Công ty→Phân xưởng — lô của 1 đề nghị
            # pending luôn chắc chắn không HOLD (create_transfer_px_request đã chặn cứng từ đầu).
            "can_edit": req.status == "pending"}


def _get_transfer_px_request(db, request_id) -> TransferPxRequest:
    req = db.get(TransferPxRequest, request_id)
    if not req:
        raise NotFoundError("Đề nghị điều chuyển không tồn tại.")
    return req


def _assert_transfer_qty_not_double_booked(db: Session, model, lot, quantity: float,
                                           exclude_request_id: str = None) -> None:
    """Chặn "xí phần trùng" trên CÙNG 1 lô: tạo/sửa đề nghị điều chuyển KHÔNG khoá tồn ngay (chỉ
    khoá lúc DUYỆT), nên 2 đề nghị pending trên cùng 1 lô có thể mỗi cái đều hợp lệ RIÊNG LẺ lúc
    tạo (đều thấy đủ tồn) nhưng cộng lại vượt tồn thật — phiếu tạo sau chỉ lộ ra lúc DUYỆT mới
    biết bị thiếu, phải tra ngược mới hiểu vì sao (phát hiện thực tế 2026-09-24: DCKP-20260914-
    6BFD4 xin 50.000kg trong khi lô chỉ còn 18.900kg do 1 đề nghị KHÁC tạo trước đó, 31.100kg, đã
    được duyệt trước — cả 2 đều hợp lệ lúc tự tạo). Trừ sẵn tổng SL các đề nghị "pending" KHÁC
    trên cùng lô (loại trừ chính đề nghị đang sửa, nếu có) khỏi tồn khả dụng trước khi so sánh —
    báo NGAY lúc tạo/sửa thay vì để đến lúc duyệt mới biết."""
    conds = [model.lot_id == lot.lot_id, model.status == "pending"]
    if exclude_request_id:
        conds.append(model.request_id != exclude_request_id)
    other_pending = db.execute(select(func.coalesce(func.sum(model.quantity), 0.0)).where(*conds)).scalar() or 0.0
    available = round(lot.quantity - other_pending, 4)
    if quantity <= 0 or quantity > available + 1e-6:
        extra = (f" (đã có {other_pending:g} {lot.uom} đang chờ duyệt ở (các) đề nghị khác trên "
                f"cùng lô này)" if other_pending > 1e-6 else "")
        raise DomainError(f"Số lượng đề nghị không hợp lệ — tồn thực tế {lot.quantity:g} {lot.uom}"
                          f"{extra}, chỉ còn tối đa {available:g} {lot.uom} có thể đề nghị thêm.")


def _assert_transfer_date_has_stock(db: Session, lot, quantity: float, location: str, ts) -> None:
    """Chặn DUYỆT điều chuyển với `ts` ("Ngày đề nghị điều chuyển") SỚM HƠN lúc lô thực sự có đủ
    tồn ở `location` — cùng lớp lỗi "backdated transfer trước khi nhận kho" đã phát hiện+vá ở
    fulfill_request_line/fulfill_all_lines (2026-09-18, dùng asof_cap/lot_on_hand_as_of) nhưng
    TRƯỚC ĐÂY bị sót ở approve_transfer_px_request/approve_transfer_kcpx_request — 2 hàm này gọi
    thẳng transfer(ts=req.requested_transfer_date) không hề kiểm tra gì, cho phép ghi StockMovement
    ở 1 ngày mà lô còn chưa tồn tại đủ số lượng đó (phát hiện khi rà soát toàn bộ luồng Đề nghị/
    Điều chuyển 2026-10-11, theo yêu cầu người dùng). `ts=None` (không khai ngày) bỏ qua — khi đó
    transfer() tự dùng utcnow() thật, không có gì để kiểm tra lùi ngày."""
    if ts is None:
        return
    rows = lot_on_hand_as_of(db, ts, location)
    cap = next((r["quantity"] for r in rows if r["lot_id"] == lot.lot_id), 0.0)
    if cap + 1e-6 < quantity:
        raise DomainError(
            f"Lô {lot.lot_code} chưa đủ tồn ở {location} tính đến ngày {ts:%d/%m/%Y} (ngày đề "
            f"nghị điều chuyển) — chỉ có {cap:g} {lot.uom} vào thời điểm đó, không thể duyệt với "
            "ngày này.")


def create_transfer_px_request(db: Session, lot_id: str, quantity: float, user: User,
                               reason: str = None, requested_transfer_date=None) -> dict:
    """Thủ kho phân xưởng tạo đề nghị điều chuyển 1 lô về Kho công ty — chưa động tồn kho.
    `requested_transfer_date` (tuỳ chọn): "Ngày đề nghị điều chuyển" — dùng làm `ts` hiệu lực
    của StockMovement khi Kho công ty duyệt, mirror TransferKcPxRequest.requested_transfer_date
    (yêu cầu người dùng 2026-09-16)."""
    require_perm(user, "warehouse.request")
    lot = _lot(db, lot_id)
    if not _is_workshop_location(lot.location):
        raise DomainError(f"Lô {lot.lot_code} không ở Kho phân xưởng — chỉ đề nghị điều chuyển "
                          "được lô đang ở kho phân xưởng.")
    if lot.status == LotStatus.ON_HOLD.value:
        raise DomainError(f"Lô {lot.lot_code} đang HOLD, không được đề nghị điều chuyển.")
    _assert_transfer_qty_not_double_booked(db, TransferPxRequest, lot, quantity)
    req = TransferPxRequest(request_id=new_id(), request_code=f"DCPX-{utcnow():%Y%m%d}-{new_id()[:5].upper()}",
                            lot_id=lot_id, quantity=quantity, uom=lot.uom, reason=reason,
                            requested_transfer_date=requested_transfer_date,
                            status="pending", created_by=user.username, created_at=utcnow())
    db.add(req)
    record_audit(db, entity_type="transfer_px_request", entity_id=req.request_id, action="create",
                actor=user, after={"lot_id": lot_id, "quantity": quantity})
    db.commit()
    db.refresh(req)
    return _transfer_px_request_dict(req)


def update_transfer_px_request(db: Session, request_id: str, quantity: float, reason: str,
                               user: User, requested_transfer_date=None,
                               requested_transfer_date_set: bool = False) -> dict:
    """Sửa đề nghị điều chuyển Phân xưởng → Công ty — CHỈ khi còn "pending" (chưa Kho công ty
    duyệt/từ chối). Sửa được số lượng/lý do/"Ngày đề nghị điều chuyển" (không đổi lô — đổi lô
    coi như huỷ rồi tạo đề nghị mới, tránh phức tạp việc dò lại trạng thái khoá/HOLD của lô
    khác). Không cần chặn theo QC như chiều Công ty→Phân xưởng: create_transfer_px_request() đã
    chặn cứng không cho tạo đề nghị với lô đang HOLD ngay từ đầu, nên lô của 1 đề nghị pending
    luôn chắc chắn không HOLD. `requested_transfer_date_set` phân biệt "không gửi field này"
    (giữ nguyên) với "gửi None" (xoá về rỗng), mirror update_transfer_kcpx_request."""
    require_perm(user, "warehouse.request")
    req = _get_transfer_px_request(db, request_id)
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}) — không thể sửa.")
    lot = _lot(db, req.lot_id)
    _assert_transfer_qty_not_double_booked(db, TransferPxRequest, lot, quantity, exclude_request_id=req.request_id)
    req.quantity = quantity
    req.reason = reason
    if requested_transfer_date_set:
        req.requested_transfer_date = requested_transfer_date
    record_audit(db, entity_type="transfer_px_request", entity_id=req.request_id, action="update",
                actor=user, after={"quantity": quantity, "reason": reason})
    db.commit()
    db.refresh(req)
    return _transfer_px_request_dict(req)


def cancel_transfer_px_request(db: Session, request_id: str, user: User) -> dict:
    """Xóa (huỷ mềm — giữ lại trong lịch sử) đề nghị điều chuyển Phân xưởng → Công ty — CHỈ khi
    còn "pending"."""
    require_perm(user, "warehouse.request")
    req = _get_transfer_px_request(db, request_id)
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}) — không thể xóa.")
    req.status = "cancelled"
    record_audit(db, entity_type="transfer_px_request", entity_id=req.request_id, action="cancel", actor=user)
    db.commit()
    db.refresh(req)
    return _transfer_px_request_dict(req)


def list_transfer_px_requests(db: Session, status: str = None, limit: int = 500,
                              offset: int = 0) -> list[dict]:
    limit = max(1, min(limit or 500, 2000))
    offset = max(0, offset or 0)
    stmt = select(TransferPxRequest).order_by(TransferPxRequest.created_at.desc()).limit(limit).offset(offset)
    if status:
        stmt = stmt.where(TransferPxRequest.status == status)
    rows = db.execute(stmt).scalars().all()
    return [_transfer_px_request_dict(r) for r in rows]


def approve_transfer_px_request(db: Session, request_id: str, user: User) -> dict:
    """Thủ kho công ty duyệt — lúc này MỚI thật sự chuyển lô (tăng tồn Kho công ty, giảm tồn
    Kho phân xưởng) qua transfer(). Chốt bằng _assert_location_scope("Kho công ty") — không chỉ
    require_perm — để người tạo đề nghị (Kho phân xưởng, cũng có warehouse.receive cho việc kiểm
    kê riêng của họ) KHÔNG tự duyệt được đề nghị của chính mình (maker-checker)."""
    require_perm(user, "warehouse.receive")
    _assert_location_scope(user, "Kho công ty")
    req = _get_transfer_px_request(db, request_id)
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}).")
    lot = _lot(db, req.lot_id)
    if not _is_workshop_location(lot.location):
        raise DomainError(f"Lô {lot.lot_code} hiện không còn ở Kho phân xưởng — có thể đã được "
                          "xử lý bởi thao tác khác.")
    _assert_transfer_date_has_stock(db, lot, req.quantity, "Kho phân xưởng", req.requested_transfer_date)
    # Chốt NGUYÊN TỬ pending->approved NGAY TRƯỚC khi chuyển kho (rà soát 2026-12, lỗi #10
    # "ultrareview"): check "req.status" ở trên chỉ đọc thường, không khóa — with_for_update()
    # KHÔNG khóa thật trên dialect SQL Server (xem _lock_lot/_adjust_lot_quantity_atomic, lỗi #1)
    # nên không dùng được — thay bằng 1 UPDATE nguyên tử WHERE status='pending', kiểm rowcount.
    approved_at = utcnow()
    claimed = db.execute(
        update(TransferPxRequest)
        .where(TransferPxRequest.request_id == request_id, TransferPxRequest.status == "pending")
        .values(status="approved", approved_by=user.username, approved_at=approved_at, reversed=False)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        raise DomainError(f"Đề nghị {req.request_code} vừa được xử lý bởi 1 thao tác khác gần như đồng thời.")
    req.status, req.approved_by, req.approved_at, req.reversed = "approved", user.username, approved_at, False
    result = transfer(db, req.lot_id, req.quantity, "Kho công ty", user, reason=req.reason,
                      mode="dieu_chuyen", ts=req.requested_transfer_date)
    req.movement_id = result["movement_id"]
    record_audit(db, entity_type="transfer_px_request", entity_id=req.request_id, action="approve", actor=user)
    db.commit()
    db.refresh(req)
    return _transfer_px_request_dict(req)


def reject_transfer_px_request(db: Session, request_id: str, user: User, reason: str = None) -> dict:
    require_perm(user, "warehouse.receive")
    _assert_location_scope(user, "Kho công ty")
    req = _get_transfer_px_request(db, request_id)
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}).")
    req.status = "rejected"
    req.rejected_by = user.username
    req.rejected_at = utcnow()
    req.reject_reason = reason
    record_audit(db, entity_type="transfer_px_request", entity_id=req.request_id, action="reject",
                actor=user, after={"reason": reason})
    db.commit()
    db.refresh(req)
    return _transfer_px_request_dict(req)


def undo_transfer_px_request(db: Session, request_id: str, user: User) -> dict:
    """Hoàn tác đề nghị ĐÃ duyệt — trả lô về lại Kho phân xưởng VÀ đưa phiếu về lại trạng thái
    "pending" (chưa duyệt) để thủ kho công ty xử lý lại (duyệt lại hoặc từ chối) — không giữ
    nguyên trạng thái "approved" như StockMovement.reversed (đây là phiếu đề nghị, không phải
    sổ giao dịch, nên hoàn tác nghĩa là coi như CHƯA từng duyệt). "Chia rõ 2 quyền khác nhau"
    (yêu cầu ban đầu) áp dụng cho tạo (warehouse.request, phía phân xưởng) và duyệt/từ chối
    (warehouse.receive, phía công ty) — SAU KHI đã duyệt, đề nghị coi như khóa lại, chỉ ADMIN
    mới hoàn tác được (mirror đúng khóa của chiều 2 — xem undo_issue mode=dieu_chuyen_nha_may)."""
    req = _get_transfer_px_request(db, request_id)
    if req.status != "approved":
        raise DomainError(f"Chỉ hoàn tác được đề nghị đã duyệt (trạng thái hiện tại: {req.status}).")
    require_role(user, Role.ADMIN)
    # Dùng lot_id THẬT của giao dịch đã duyệt (StockMovement.lot_id), không phải req.lot_id gốc —
    # nếu lúc duyệt chỉ chuyển 1 phần lô, transfer() đã tách ra 1 lô mới mang đúng số lượng đó;
    # req.lot_id vẫn là lô gốc còn ở Kho phân xưởng với phần dư, không phải lô đã sang Kho công ty.
    mv = db.get(StockMovement, req.movement_id) if req.movement_id else None
    lot_id_to_revert = mv.lot_id if mv else req.lot_id
    if req.movement_id and _lot_touched_since(db, lot_id_to_revert, req.movement_id):
        raise DomainError("Lô đã bị xuất/điều chuyển/tiêu thụ tiếp sau khi nhận — không thể hoàn tác.")
    # Chốt NGUYÊN TỬ approved->pending NGAY TRƯỚC khi chuyển kho hoàn tác (rà soát 2026-12, lỗi
    # #10 "ultrareview"): check "req.status" ở trên chỉ đọc thường — with_for_update() KHÔNG khóa
    # thật trên dialect SQL Server (xem _lock_lot/_adjust_lot_quantity_atomic, lỗi #1) nên không
    # dùng được — thay bằng 1 UPDATE nguyên tử WHERE status='approved', kiểm rowcount: bấm đúp
    # "Hoàn tác" gần như đồng thời chỉ 1 lần "thắng", lần còn lại bị chặn trước khi transfer().
    claimed = db.execute(
        update(TransferPxRequest)
        .where(TransferPxRequest.request_id == request_id, TransferPxRequest.status == "approved")
        .values(status="pending", approved_by=None, approved_at=None, movement_id=None, reversed=True)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        raise DomainError(f"Đề nghị {req.request_code} vừa được xử lý bởi 1 thao tác khác gần như đồng thời.")
    req.status, req.approved_by, req.approved_at = "pending", None, None
    req.movement_id, req.reversed = None, True
    # ts=mv.ts (mirror undo_fulfill_line, sửa cùng ngày 2026-09-29): nếu không truyền, transfer()
    # mặc định lấy "bây giờ" — cặp điều chuyển/hoàn tác sẽ KHÔNG triệt tiêu nhau khi dựng lại tồn
    # as-of ở các mốc GIỮA 2 ngày đó (bug thực tế phát hiện qua audit vật tư 2NC02, phiếu
    # DCKP-20260911-00844). Không có `mv` (movement_id cũ/thiếu) thì đành giữ mặc định "bây giờ".
    transfer(db, lot_id_to_revert, req.quantity, "Kho phân xưởng", user,
            reason=f"Hoàn tác điều chuyển {req.request_code}", mode="dieu_chuyen",
            ts=mv.ts if mv else None, reversal_of=mv.movement_id if mv else None)
    if mv:
        # Đánh dấu ĐÃ hoàn tác trên chính StockMovement gốc đang bị hoàn tác (mirror
        # undo_fulfill_line/undo_issue) — trước đây chỉ set req.reversed (bản ghi đề nghị), bỏ sót
        # cờ này trên StockMovement (audit 2026-10-04).
        mv.reversed = True
    record_audit(db, entity_type="transfer_px_request", entity_id=req.request_id, action="undo", actor=user)
    db.commit()
    db.refresh(req)
    return _transfer_px_request_dict(req)


def _kcpx_can_edit(db: Session, req: TransferKcPxRequest, lot_status_bulk: dict = None) -> bool:
    """`can_edit` hiện ở FE (nút Sửa/Xóa, mirror sang_ngang's can_edit) — True khi còn pending VÀ
    (đề nghị này không bắt qua KCS HOẶC lô còn đang "Chờ KCS duyệt"), xem _assert_kcpx_editable.
    Tra theo req.require_kcs (quyết định GỐC lúc tạo) — không suy lại từ material mỗi lần đọc.

    `lot_status_bulk` (tùy chọn, {lot_id: status}) — list_transfer_kcpx_requests tự tải HÀNG LOẠT
    1 lần cho cả trang thay vì mỗi phiếu 1 truy vấn riêng qua db.get (audit hiệu năng 2026-12-02,
    cùng lớp lỗi N+1 đã sửa ở _sang_ngang_dict/list_sang_ngang_requests)."""
    if req.status != "pending":
        return False
    if lot_status_bulk is not None:
        status = lot_status_bulk.get(req.lot_id)
        if status is None:
            return False
    else:
        lot = db.get(MaterialLot, req.lot_id)
        if not lot:
            return False
        status = lot.status
    return not (req.require_kcs and status != LotStatus.ON_HOLD.value)


def _transfer_kcpx_dict(db: Session, req: TransferKcPxRequest, lot_status_bulk: dict = None) -> dict:
    return {"request_id": req.request_id, "request_code": req.request_code, "lot_id": req.lot_id,
            "quantity": req.quantity, "uom": req.uom, "reason": req.reason, "status": req.status,
            "movement_id": req.movement_id, "workshop_location_id": req.workshop_location_id,
            "requested_transfer_date": req.requested_transfer_date,
            "reversed": req.reversed, "require_kcs": req.require_kcs,
            "created_by": req.created_by, "created_at": req.created_at,
            "approved_by": req.approved_by, "approved_at": req.approved_at,
            "rejected_by": req.rejected_by, "rejected_at": req.rejected_at,
            "reject_reason": req.reject_reason,
            "can_edit": _kcpx_can_edit(db, req, lot_status_bulk)}


def _get_transfer_kcpx_request(db, request_id) -> TransferKcPxRequest:
    req = db.get(TransferKcPxRequest, request_id)
    if not req:
        raise NotFoundError("Đề nghị điều chuyển không tồn tại.")
    return req


def create_transfer_kcpx_request(db: Session, lot_id: str, quantity: float, user: User,
                                 reason: str = None, requested_transfer_date=None,
                                 require_kcs: bool = False) -> dict:
    """Kho công ty tạo đề nghị điều chuyển 1 lô ĐANG CÓ SẴN sang Kho phân xưởng — chưa động tồn
    kho. `require_kcs` (tick chọn lúc tạo, mặc định KHÔNG chọn) quyết định có đưa lô về HOLD ngay
    lúc tạo (dù đang Released) để buộc KCS duyệt lại trước khi Phân xưởng duyệt được hay không —
    KHÔNG còn tự suy theo vật tư có chỉ tiêu chất lượng bắt buộc trong Danh mục nữa (yêu cầu người
    dùng 2026-09-30: "nếu chọn tích vào đó thì mới cần KCS nhập chỉ tiêu, nếu không chọn thì mặc
    định lô đó chuyển sang phân xưởng để duyệt, không cần duyệt qua KCS"). Trước đây tự động HOLD
    khi vật tư có chỉ tiêu bắt buộc (lô có thể đã nằm kho một thời gian, không được coi là "vẫn
    còn hợp lệ" chỉ vì đã qua QC từ trước, mirror lý do receive() làm vậy khi cộng dồn lô cũ) —
    giờ người tạo đề nghị tự quyết định, lưu lại lựa chọn trên chính đề nghị."""
    require_perm(user, "warehouse.issue")
    lot = _lot(db, lot_id)
    if _is_workshop_location(lot.location):
        raise DomainError(f"Lô {lot.lot_code} đang ở Kho phân xưởng — chỉ tạo được đề nghị cho "
                          "lô đang ở Kho công ty.")
    _assert_location_scope(user, lot.location)
    _assert_transfer_qty_not_double_booked(db, TransferKcPxRequest, lot, quantity)
    if require_kcs:
        lot.status = LotStatus.ON_HOLD.value
    req = TransferKcPxRequest(request_id=new_id(),
                              request_code=f"DCKP-{utcnow():%Y%m%d}-{new_id()[:5].upper()}",
                              lot_id=lot_id, quantity=quantity, uom=lot.uom, reason=reason,
                              requested_transfer_date=requested_transfer_date, require_kcs=require_kcs,
                              status="pending", created_by=user.username, created_at=utcnow())
    db.add(req)
    record_audit(db, entity_type="transfer_kcpx_request", entity_id=req.request_id, action="create",
                actor=user, after={"lot_id": lot_id, "quantity": quantity, "require_kcs": require_kcs})
    db.commit()
    db.refresh(req)
    return _transfer_kcpx_dict(db, req)


def _assert_kcpx_editable(db: Session, req: TransferKcPxRequest, lot: MaterialLot) -> None:
    """Chặn sửa/xóa nếu KCS ĐÃ duyệt xong lô (yêu cầu người dùng 2026-09-14: chỉ cho sửa/xóa khi
    lô còn "Chờ KCS duyệt") — đề nghị KHÔNG tick "cần KCS" lúc tạo (req.require_kcs=False) thì
    không có khái niệm "chờ KCS" nên luôn cho sửa/xóa trong lúc còn pending, không bị chặn bởi
    điều kiện này."""
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}) — không thể sửa/xóa.")
    if req.require_kcs and lot.status != LotStatus.ON_HOLD.value:
        raise DomainError(f"Lô {lot.lot_code} đã được KCS duyệt xong — không thể sửa/xóa đề nghị này nữa.")


def update_transfer_kcpx_request(db: Session, request_id: str, quantity: float, reason: str,
                                 user: User, requested_transfer_date=None,
                                 requested_transfer_date_set: bool = False) -> dict:
    """Sửa đề nghị điều chuyển Công ty → Phân xưởng — số lượng/lý do/"Ngày đề nghị điều chuyển"
    (không đổi lô, xem update_transfer_px_request). CHỈ khi còn pending VÀ (vật tư không cần KCS
    HOẶC lô còn đang "Chờ KCS duyệt" — xem _assert_kcpx_editable). `requested_transfer_date_set`
    phân biệt "không gửi field này" (giữ nguyên) với "gửi None" (xoá về rỗng), mirror
    update_request."""
    require_perm(user, "warehouse.issue")
    req = _get_transfer_kcpx_request(db, request_id)
    lot = _lot(db, req.lot_id)
    _assert_kcpx_editable(db, req, lot)
    _assert_transfer_qty_not_double_booked(db, TransferKcPxRequest, lot, quantity, exclude_request_id=req.request_id)
    req.quantity = quantity
    req.reason = reason
    if requested_transfer_date_set:
        req.requested_transfer_date = requested_transfer_date
    record_audit(db, entity_type="transfer_kcpx_request", entity_id=req.request_id, action="update",
                actor=user, after={"quantity": quantity, "reason": reason})
    db.commit()
    db.refresh(req)
    return _transfer_kcpx_dict(db, req)


def cancel_transfer_kcpx_request(db: Session, request_id: str, user: User) -> dict:
    """Xóa (huỷ mềm) đề nghị điều chuyển Công ty → Phân xưởng — cùng điều kiện update (xem
    _assert_kcpx_editable). KHÔNG tự trả lô về lại trạng thái QC trước đó (nếu đã bị đưa về HOLD
    lúc tạo) — giữ nguyên như quy ước hủy đề nghị nhận kho hiện có, tránh suy đoán sai trạng thái
    gốc của lô."""
    require_perm(user, "warehouse.issue")
    req = _get_transfer_kcpx_request(db, request_id)
    lot = _lot(db, req.lot_id)
    _assert_kcpx_editable(db, req, lot)
    req.status = "cancelled"
    record_audit(db, entity_type="transfer_kcpx_request", entity_id=req.request_id, action="cancel", actor=user)
    db.commit()
    db.refresh(req)
    return _transfer_kcpx_dict(db, req)


def list_transfer_kcpx_requests(db: Session, status: str = None, limit: int = 500,
                                offset: int = 0) -> list[dict]:
    limit = max(1, min(limit or 500, 2000))
    offset = max(0, offset or 0)
    stmt = select(TransferKcPxRequest).order_by(TransferKcPxRequest.created_at.desc()).limit(limit).offset(offset)
    if status:
        stmt = stmt.where(TransferKcPxRequest.status == status)
    rows = db.execute(stmt).scalars().all()
    lot_ids = [r.lot_id for r in rows]
    lot_status_bulk = dict(execute_in_chunks(db, lambda chunk: select(
        MaterialLot.lot_id, MaterialLot.status).where(MaterialLot.lot_id.in_(chunk)), lot_ids)) if lot_ids else {}
    return [_transfer_kcpx_dict(db, r, lot_status_bulk) for r in rows]


def approve_transfer_kcpx_request(db: Session, request_id: str, workshop_location_id: str,
                                  user: User) -> dict:
    """Thủ kho phân xưởng duyệt — BẮT BUỘC chọn vị trí cất tại Phân xưởng. Chốt bằng
    _assert_location_scope("Kho phân xưởng") để người tạo đề nghị (Kho công ty) KHÔNG tự duyệt
    được đề nghị của chính mình (maker-checker, mirror approve_sang_ngang). Nếu đề nghị có tick
    "cần KCS" (require_kcs) và lô vẫn đang HOLD (chưa qua KCS), chặn duyệt."""
    require_perm(user, "warehouse.request")
    _assert_location_scope(user, "Kho phân xưởng")
    req = _get_transfer_kcpx_request(db, request_id)
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}).")
    if not workshop_location_id:
        raise DomainError("Phải chọn vị trí cất tại Kho phân xưởng trước khi duyệt.")
    wsloc = db.get(MaterialLocation, workshop_location_id)
    if not wsloc or not wsloc.active or wsloc.scope not in ("phan_xuong", "ca_hai"):
        raise DomainError("Vị trí kho phân xưởng không hợp lệ.")
    lot = _lot(db, req.lot_id)
    if _is_workshop_location(lot.location):
        raise DomainError(f"Lô {lot.lot_code} hiện không còn ở Kho công ty — có thể đã được "
                          "xử lý bởi thao tác khác.")
    if lot.status == LotStatus.ON_HOLD.value:
        raise DomainError(f"Lô {lot.lot_code} đang chờ KCS khai báo/duyệt chỉ tiêu chất lượng — "
                          "chưa thể nhận vào Kho phân xưởng.")
    _assert_transfer_date_has_stock(db, lot, req.quantity, "Kho công ty", req.requested_transfer_date)
    # Chốt NGUYÊN TỬ pending->approved NGAY TRƯỚC khi chuyển kho (rà soát 2026-12, lỗi #10
    # "ultrareview") — xem comment ở approve_transfer_px_request (with_for_update() không khóa
    # thật trên SQL Server, lỗi #1).
    approved_at = utcnow()
    claimed = db.execute(
        update(TransferKcPxRequest)
        .where(TransferKcPxRequest.request_id == request_id, TransferKcPxRequest.status == "pending")
        .values(status="approved", approved_by=user.username, approved_at=approved_at, reversed=False,
                workshop_location_id=workshop_location_id)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        raise DomainError(f"Đề nghị {req.request_code} vừa được xử lý bởi 1 thao tác khác gần như đồng thời.")
    req.status, req.approved_by, req.approved_at = "approved", user.username, approved_at
    req.reversed, req.workshop_location_id = False, workshop_location_id
    result = _transfer_lot(db, req.lot_id, req.quantity, "Kho phân xưởng", user, reason=req.reason,
                           mode="dieu_chuyen_kcpx", ts=req.requested_transfer_date)
    moved_lot = db.get(MaterialLot, result["lot_id"])
    moved_lot.workshop_location_id = workshop_location_id
    moved_lot.location_id = None  # rời khỏi vị trí kho công ty (nếu có)
    req.movement_id = result["movement_id"]
    record_audit(db, entity_type="transfer_kcpx_request", entity_id=req.request_id, action="approve", actor=user)
    db.commit()
    db.refresh(req)
    return _transfer_kcpx_dict(db, req)


def reject_transfer_kcpx_request(db: Session, request_id: str, user: User, reason: str = None) -> dict:
    require_perm(user, "warehouse.request")
    _assert_location_scope(user, "Kho phân xưởng")
    req = _get_transfer_kcpx_request(db, request_id)
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}).")
    req.status = "rejected"
    req.rejected_by = user.username
    req.rejected_at = utcnow()
    req.reject_reason = reason
    record_audit(db, entity_type="transfer_kcpx_request", entity_id=req.request_id, action="reject",
                actor=user, after={"reason": reason})
    db.commit()
    db.refresh(req)
    return _transfer_kcpx_dict(db, req)


def undo_transfer_kcpx_request(db: Session, request_id: str, user: User) -> dict:
    """Hoàn tác đề nghị ĐÃ duyệt — trả lô về lại Kho công ty VÀ đưa phiếu về lại "pending" để xử
    lý lại (mirror undo_transfer_px_request/undo_sang_ngang) — chỉ ADMIN mới hoàn tác được sau
    khi đã duyệt."""
    req = _get_transfer_kcpx_request(db, request_id)
    if req.status != "approved":
        raise DomainError(f"Chỉ hoàn tác được đề nghị đã duyệt (trạng thái hiện tại: {req.status}).")
    require_role(user, Role.ADMIN)
    mv = db.get(StockMovement, req.movement_id) if req.movement_id else None
    lot_id_to_revert = mv.lot_id if mv else req.lot_id
    if req.movement_id and _lot_touched_since(db, lot_id_to_revert, req.movement_id):
        raise DomainError("Lô đã bị xuất/điều chuyển/tiêu thụ tiếp sau khi nhận — không thể hoàn tác.")
    # Chốt NGUYÊN TỬ approved->pending NGAY TRƯỚC khi chuyển kho hoàn tác (rà soát 2026-12, lỗi
    # #10 "ultrareview") — xem comment ở undo_transfer_px_request.
    claimed = db.execute(
        update(TransferKcPxRequest)
        .where(TransferKcPxRequest.request_id == request_id, TransferKcPxRequest.status == "approved")
        .values(status="pending", approved_by=None, approved_at=None, movement_id=None,
                workshop_location_id=None, reversed=True)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        raise DomainError(f"Đề nghị {req.request_code} vừa được xử lý bởi 1 thao tác khác gần như đồng thời.")
    req.status, req.approved_by, req.approved_at = "pending", None, None
    req.movement_id, req.workshop_location_id, req.reversed = None, None, True
    # ts=mv.ts — xem giải thích ở undo_transfer_px_request (mirror hệt, cùng bug; đây chính là
    # nguyên nhân bug thực tế phát hiện ở vật tư 2NC02, phiếu DCKP-20260911-00844).
    result = transfer(db, lot_id_to_revert, req.quantity, "Kho công ty", user,
                      reason=f"Hoàn tác điều chuyển {req.request_code}", mode="dieu_chuyen_kcpx",
                      ts=mv.ts if mv else None, reversal_of=mv.movement_id if mv else None)
    reverted_lot = db.get(MaterialLot, result["lot_id"])
    reverted_lot.workshop_location_id = None
    if mv:
        # Đánh dấu ĐÃ hoàn tác trên chính StockMovement gốc — mirror undo_fulfill_line/undo_issue
        # (audit 2026-10-04, xem giải thích ở undo_transfer_px_request).
        mv.reversed = True
    record_audit(db, entity_type="transfer_kcpx_request", entity_id=req.request_id, action="undo", actor=user)
    db.commit()
    db.refresh(req)
    return _transfer_kcpx_dict(db, req)


def _sang_ngang_dict(db: Session, req: SangNgangRequest, received_at_bulk: dict = None) -> dict:
    # "Ngày xuất sang ngang" (received_at) = ts của StockMovement receipt GỐC (tạo lúc khai báo,
    # có thể đã khai lùi ngày qua form) — khác "Ngày lập phiếu" (created_at, luôn là lúc submit
    # form thật) — yêu cầu người dùng 2026-09-08.
    # `received_at_bulk` (tùy chọn, {receipt_movement_id: ts}) — list_sang_ngang_requests tự tải
    # HÀNG LOẠT 1 lần cho CẢ TRANG thay vì mỗi phiếu 1 truy vấn riêng qua db.get (audit hiệu năng
    # 2026-12-02 — API này mất 1,4s cho ~500 phiếu, đứng thứ 2 trong các API chậm nhất module
    # "Kho NVL công ty").
    received_at = None
    if req.receipt_movement_id:
        if received_at_bulk is not None:
            received_at = received_at_bulk.get(req.receipt_movement_id)
        else:
            mv = db.get(StockMovement, req.receipt_movement_id)
            if mv:
                received_at = mv.ts
    return {"request_id": req.request_id, "request_code": req.request_code, "lot_id": req.lot_id,
            "quantity": req.quantity, "uom": req.uom, "reason": req.reason, "status": req.status,
            "movement_id": req.movement_id, "reversed": req.reversed,
            "created_by": req.created_by, "created_at": req.created_at, "received_at": received_at,
            "approved_by": req.approved_by, "approved_at": req.approved_at,
            "rejected_by": req.rejected_by, "rejected_at": req.rejected_at,
            "reject_reason": req.reject_reason,
            "can_edit": req.status != "approved"}


def _get_sang_ngang(db, request_id) -> SangNgangRequest:
    req = db.get(SangNgangRequest, request_id)
    if not req:
        raise NotFoundError("Đề nghị xuất sang ngang không tồn tại.")
    return req


def create_sang_ngang(db: Session, payload: dict, user: User) -> dict:
    """Thủ kho công ty khai báo "Xuất sang ngang": hàng về CẬP KHO CÔNG TY (gọi receive() y hệt
    Nhập kho thường — tăng tồn công ty, ghi StockMovement type=receipt, HOLD nếu vật tư có chỉ
    tiêu bắt buộc) rồi tạo đề nghị này — CHƯA chuyển vị trí lô, chỉ khi Thủ kho phân xưởng duyệt
    mới thật sự sang Kho phân xưởng (xem approve_sang_ngang)."""
    payload = dict(payload)
    payload["location"] = "Kho công ty"
    receipt = receive(db, payload, user)
    req = SangNgangRequest(request_id=new_id(), request_code=f"SNG-{utcnow():%Y%m%d}-{new_id()[:5].upper()}",
                          lot_id=receipt["lot_id"], quantity=float(payload["quantity"]),
                          uom=payload.get("uom", "kg"), reason=payload.get("reason"),
                          status="pending", created_by=user.username, created_at=utcnow(),
                          receipt_movement_id=receipt["movement_id"])
    db.add(req)
    record_audit(db, entity_type="sang_ngang_request", entity_id=req.request_id, action="create",
                actor=user, after={"lot_id": receipt["lot_id"], "quantity": payload["quantity"]})
    db.commit()
    db.refresh(req)
    return _sang_ngang_dict(db, req)


def list_sang_ngang_requests(db: Session, status: str = None, limit: int = 500,
                             offset: int = 0) -> list[dict]:
    limit = max(1, min(limit or 500, 2000))
    offset = max(0, offset or 0)
    stmt = select(SangNgangRequest).order_by(SangNgangRequest.created_at.desc()).limit(limit).offset(offset)
    if status:
        stmt = stmt.where(SangNgangRequest.status == status)
    rows = db.execute(stmt).scalars().all()
    movement_ids = [r.receipt_movement_id for r in rows if r.receipt_movement_id]
    received_at_bulk = dict(execute_in_chunks(db, lambda chunk: select(
        StockMovement.movement_id, StockMovement.ts).where(
        StockMovement.movement_id.in_(chunk)), movement_ids)) if movement_ids else {}
    return [_sang_ngang_dict(db, r, received_at_bulk) for r in rows]


def approve_sang_ngang(db: Session, request_id: str, user: User) -> dict:
    """Thủ kho phân xưởng duyệt — lúc này MỚI thật sự chuyển lô (giảm tồn Kho công ty, tăng tồn
    Kho phân xưởng) qua transfer(). Chốt bằng _assert_location_scope("Kho phân xưởng") để người
    tạo đề nghị (Kho công ty) KHÔNG tự duyệt được đề nghị của chính mình (maker-checker). Nếu vật
    tư có chỉ tiêu chất lượng bắt buộc và lô vẫn đang HOLD (chưa qua KCS), chặn duyệt."""
    require_perm(user, "warehouse.request")
    _assert_location_scope(user, "Kho phân xưởng")
    req = _get_sang_ngang(db, request_id)
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}).")
    lot = _lot(db, req.lot_id)
    if _is_workshop_location(lot.location):
        raise DomainError(f"Lô {lot.lot_code} hiện không còn ở Kho công ty — có thể đã được "
                          "xử lý bởi thao tác khác.")
    if lot.status == LotStatus.ON_HOLD.value:
        raise DomainError(f"Lô {lot.lot_code} đang chờ KCS khai báo/duyệt chỉ tiêu chất lượng — "
                          "chưa thể nhận vào Kho phân xưởng.")
    # Chốt NGUYÊN TỬ pending->approved NGAY TRƯỚC khi chuyển kho (rà soát 2026-12, lỗi #10
    # "ultrareview" — hàm report nêu đích danh): check "req.status" ở trên chỉ đọc thường —
    # with_for_update() KHÔNG khóa thật trên dialect SQL Server (xem _lock_lot/
    # _adjust_lot_quantity_atomic, lỗi #1) nên không dùng được — thay bằng 1 UPDATE nguyên tử
    # WHERE status='pending', kiểm rowcount.
    approved_at = utcnow()
    claimed = db.execute(
        update(SangNgangRequest)
        .where(SangNgangRequest.request_id == request_id, SangNgangRequest.status == "pending")
        .values(status="approved", approved_by=user.username, approved_at=approved_at, reversed=False)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        raise DomainError(f"Đề nghị {req.request_code} vừa được xử lý bởi 1 thao tác khác gần như đồng thời.")
    req.status, req.approved_by, req.approved_at, req.reversed = "approved", user.username, approved_at, False
    # Giao dịch transfer dùng chính "Ngày xuất sang ngang" (received_at, ts của receipt gốc ở
    # Kho công ty — có thể đã khai lùi ngày) làm ts hiệu lực, KHÔNG phải lúc Thủ kho phân xưởng
    # bấm Duyệt — để "Xem tồn kho theo 1 ngày" ở Kho phân xưởng phản ánh đúng ngày vật tư thật sự
    # được coi là về kho (yêu cầu người dùng 2026-09-09). Rỗng nếu dữ liệu cũ không có
    # receipt_movement_id -> _transfer_lot tự lùi về utcnow() thật (hành vi cũ, không đổi).
    receipt_ts = None
    if req.receipt_movement_id:
        receipt_mv = db.get(StockMovement, req.receipt_movement_id)
        if receipt_mv:
            receipt_ts = receipt_mv.ts
    result = _transfer_lot(db, req.lot_id, req.quantity, "Kho phân xưởng", user, reason=req.reason,
                           mode="sang_ngang", ts=receipt_ts)
    req.movement_id = result["movement_id"]
    record_audit(db, entity_type="sang_ngang_request", entity_id=req.request_id, action="approve", actor=user)
    db.commit()
    db.refresh(req)
    return _sang_ngang_dict(db, req)


def reject_sang_ngang(db: Session, request_id: str, user: User, reason: str = None) -> dict:
    require_perm(user, "warehouse.request")
    _assert_location_scope(user, "Kho phân xưởng")
    req = _get_sang_ngang(db, request_id)
    if req.status != "pending":
        raise DomainError(f"Đề nghị {req.request_code} đã được xử lý (trạng thái: {req.status}).")
    req.status = "rejected"
    req.rejected_by = user.username
    req.rejected_at = utcnow()
    req.reject_reason = reason
    record_audit(db, entity_type="sang_ngang_request", entity_id=req.request_id, action="reject",
                actor=user, after={"reason": reason})
    db.commit()
    db.refresh(req)
    return _sang_ngang_dict(db, req)


def resubmit_sang_ngang(db: Session, request_id: str, user: User) -> dict:
    """Gửi lại 1 đề nghị "Xuất sang ngang" đã bị Kho phân xưởng từ chối — đưa về trạng thái
    "pending" để phân xưởng duyệt lại (dùng sau khi Kho công ty đã Sửa lại số lượng/lý do sai
    qua update_sang_ngang). CHỈ áp dụng khi đang "rejected" — "pending" thì không cần gửi lại
    (đã nằm sẵn ở hàng chờ duyệt), "approved" thì lô đã thật sự chuyển kho, gửi lại không còn
    ý nghĩa. Xóa sạch dấu vết từ chối cũ (rejected_by/rejected_at/reject_reason) vì đề nghị coi
    như quay lại vòng duyệt mới — lưu lại vào audit log trước khi xóa để vẫn tra cứu được lịch
    sử từ chối trước đó."""
    require_perm(user, "warehouse.receive")
    req = _get_sang_ngang(db, request_id)
    if req.status != "rejected":
        raise DomainError(f"Chỉ gửi lại được đề nghị đang ở trạng thái 'Đã từ chối' (hiện tại: {req.status}).")
    if not req.receipt_movement_id:
        raise DomainError("Đề nghị này không có lượt nhập kho liên kết (dữ liệu cũ) — không thể gửi lại.")
    if _lot_used(db, req.lot_id):
        raise DomainError("Lô liên quan đã bị dùng bởi thao tác khác — không thể gửi lại.")
    record_audit(db, entity_type="sang_ngang_request", entity_id=req.request_id, action="resubmit",
                before={"rejected_by": req.rejected_by,
                        "rejected_at": req.rejected_at.isoformat() if req.rejected_at else None,
                        "reject_reason": req.reject_reason},
                actor=user)
    req.status = "pending"
    req.rejected_by = None
    req.rejected_at = None
    req.reject_reason = None
    db.commit()
    db.refresh(req)
    return _sang_ngang_dict(db, req)


def update_sang_ngang(db: Session, request_id: str, payload: dict, user: User) -> dict:
    """Sửa 1 đề nghị "Xuất sang ngang" — cho phép khi CHƯA được Kho phân xưởng duyệt (status
    pending hoặc rejected; đã duyệt thì lô đã thật sự chuyển kho, không còn "sửa nhập" an toàn
    nữa). Tái dùng đúng update_receipt() cho lượt nhập kho gốc (đã tự chặn nếu lô liên quan đã bị
    dùng/xuất/chuyển — dù request này chưa duyệt, lô vẫn có thể đã bị thao tác khác động vào)."""
    req = _get_sang_ngang(db, request_id)
    if req.status == "approved":
        raise DomainError(f"Đề nghị {req.request_code} đã được Kho phân xưởng duyệt — không thể sửa.")
    if not req.receipt_movement_id:
        raise DomainError("Đề nghị này không có lượt nhập kho liên kết (dữ liệu cũ) — không thể sửa.")
    update_receipt(db, req.receipt_movement_id, payload, user)
    if payload.get("quantity") is not None:
        req.quantity = float(payload["quantity"])
    if "uom" in payload and payload["uom"] is not None:
        req.uom = payload["uom"]
    if "reason" in payload:
        req.reason = payload["reason"]
    record_audit(db, entity_type="sang_ngang_request", entity_id=req.request_id, action="update",
                actor=user, after={"quantity": req.quantity, "reason": req.reason})
    db.commit()
    db.refresh(req)
    return _sang_ngang_dict(db, req)


def delete_sang_ngang(db: Session, request_id: str, user: User) -> dict:
    """Xóa 1 đề nghị "Xuất sang ngang" chưa được Kho phân xưởng duyệt (status pending hoặc
    rejected) — xóa qua delete_receipt() trên đúng lượt nhập kho gốc (tự chặn nếu lô đã dùng/đã
    khai báo QC; tự cascade xóa CHÍNH dòng đề nghị này nếu đây là lô vừa bị xóa hẳn — xem
    delete_receipt), rồi dọn nốt nếu đề nghị vẫn còn (lô còn receipt khác nên chưa bị xóa)."""
    req = _get_sang_ngang(db, request_id)
    if req.status == "approved":
        raise DomainError(f"Đề nghị {req.request_code} đã được Kho phân xưởng duyệt — không thể xóa.")
    if not req.receipt_movement_id:
        raise DomainError("Đề nghị này không có lượt nhập kho liên kết (dữ liệu cũ) — không thể xóa.")
    request_code, lot_id, status = req.request_code, req.lot_id, req.status
    result = delete_receipt(db, req.receipt_movement_id, user)
    still_there = db.get(SangNgangRequest, request_id)
    if still_there:
        record_audit(db, entity_type="sang_ngang_request", entity_id=request_id, action="delete",
                    actor=user, before={"lot_id": lot_id, "status": status})
        db.delete(still_there)
        db.commit()
    return {"deleted": True, "request_code": request_code, **result}


def undo_sang_ngang(db: Session, request_id: str, user: User) -> dict:
    """Hoàn tác đề nghị ĐÃ duyệt — trả lô về lại Kho công ty VÀ đưa phiếu về lại "pending" để
    thủ kho phân xưởng xử lý lại — CHỈ ADMIN (mirror undo_transfer_px_request)."""
    req = _get_sang_ngang(db, request_id)
    if req.status != "approved":
        raise DomainError(f"Chỉ hoàn tác được đề nghị đã duyệt (trạng thái hiện tại: {req.status}).")
    require_role(user, Role.ADMIN)
    mv = db.get(StockMovement, req.movement_id) if req.movement_id else None
    lot_id_to_revert = mv.lot_id if mv else req.lot_id
    if req.movement_id and _lot_touched_since(db, lot_id_to_revert, req.movement_id):
        raise DomainError("Lô đã bị xuất/điều chuyển/tiêu thụ tiếp sau khi nhận — không thể hoàn tác.")
    # Chốt NGUYÊN TỬ approved->pending NGAY TRƯỚC khi chuyển kho hoàn tác (rà soát 2026-12, lỗi
    # #10 "ultrareview") — xem comment ở undo_transfer_px_request.
    claimed = db.execute(
        update(SangNgangRequest)
        .where(SangNgangRequest.request_id == request_id, SangNgangRequest.status == "approved")
        .values(status="pending", approved_by=None, approved_at=None, movement_id=None, reversed=True)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        raise DomainError(f"Đề nghị {req.request_code} vừa được xử lý bởi 1 thao tác khác gần như đồng thời.")
    req.status, req.approved_by, req.approved_at = "pending", None, None
    req.movement_id, req.reversed = None, True
    # ts=mv.ts — xem giải thích ở undo_transfer_px_request (mirror hệt, cùng bug).
    _transfer_lot(db, lot_id_to_revert, req.quantity, "Kho công ty", user,
                 reason=f"Hoàn tác xuất sang ngang {req.request_code}", mode="sang_ngang",
                 ts=mv.ts if mv else None, reversal_of=mv.movement_id if mv else None)
    if mv:
        # Đánh dấu ĐÃ hoàn tác trên chính StockMovement gốc — mirror undo_fulfill_line/undo_issue
        # (audit 2026-10-04, xem giải thích ở undo_transfer_px_request).
        mv.reversed = True
    record_audit(db, entity_type="sang_ngang_request", entity_id=req.request_id, action="undo", actor=user)
    db.commit()
    db.refresh(req)
    return _sang_ngang_dict(db, req)


def return_to_supplier(db: Session, lot_id: str, quantity: float, user: User, reason: str) -> dict:
    """Xuất trả nhà cung cấp: lô hỏng/không đạt rời khỏi hệ thống hẳn — bắt buộc có lý do."""
    if not reason or not reason.strip():
        raise DomainError("Phải nhập lý do trả nhà cung cấp (vd: hàng hỏng, không đạt chỉ tiêu).")
    return issue(db, lot_id, quantity, user, mode="tra_ncc", reason=reason)


def _guard_undo_factory_transfer(db: Session, mv: StockMovement, user: User) -> None:
    """Trước khi Admin "Hoàn tác" 1 giao dịch Điều chuyển sang nhà máy khác CÓ kết nối CSDL
    (FactoryLocation.site_code) — kiểm tra dòng IncomingFactoryTransfer tương ứng bên CSDL đích:
    đã "received" (Thủ kho đích đã Nhận kho thật) thì CHẶN HẲN (hàng đã về kho đích, số liệu
    không còn khớp nếu hoàn tác bên nguồn — muốn thu hồi phải điều chuyển chiều ngược lại), còn
    "pending" thì cho hoàn tác và tự huỷ dòng chờ nhận bên đích (status="cancelled") để Thủ kho
    đích không xử lý nhầm 1 giao dịch đã bị huỷ (yêu cầu người dùng 2026-12-13)."""
    if not mv.destination_factory_id:
        return
    factory = db.get(FactoryLocation, mv.destination_factory_id)
    if not factory or not factory.site_code:
        return
    from .. import site_registry
    dest_entry = site_registry.get_site(factory.site_code)
    if not dest_entry:
        return
    own_site_code = user.site_id or site_registry.default_site_code()
    target_db = dest_entry.sessionmaker()
    try:
        row = target_db.execute(select(IncomingFactoryTransfer).where(
            IncomingFactoryTransfer.source_site_code == own_site_code,
            IncomingFactoryTransfer.source_movement_id == mv.movement_id,
        )).scalar_one_or_none()
        if not row:
            return
        if row.status == "received":
            raise DomainError(
                f"Nhà máy '{dest_entry.label}' đã Nhận kho lô này — không thể Hoàn tác, xử lý "
                "bằng điều chuyển ngược chiều nếu cần thu hồi.")
        if row.status == "pending":
            row.status = "cancelled"
            row.decided_by = user.username
            row.decided_at = utcnow()
            record_audit(target_db, entity_type="incoming_factory_transfer", entity_id=row.transfer_id,
                        action="cancel_from_source", actor=user,
                        reason=f"Nhà máy nguồn '{user.site_label or own_site_code}' đã Hoàn tác giao dịch gốc")
            target_db.commit()
    finally:
        target_db.close()


def undo_issue(db: Session, movement_id: str, user: User, strict: bool = True,
                skip_perm_check: bool = False) -> dict:
    """Hoàn lại 1 giao dịch xuất tự do (mode="tu_do") hoặc điều chuyển sang nhà máy khác
    (mode="dieu_chuyen_nha_may") — không áp dụng cho trả NCC (hàng đã rời kho thật sự) hay
    xuất theo đề nghị. Chặn hoàn 2 lần bằng cờ `reversed`.

    Điều chuyển sang nhà máy khác: CHỈ ADMIN mới hoàn tác được (mirror đúng quy ước đã áp
    dụng cho mọi "Hoàn tác" điều chuyển khác — PX↔CT, Xuất sang ngang, Xuất theo đề nghị —
    yêu cầu người dùng 2026-09-14: "tất cả hoàn tác cũng chỉ cho admin hoàn tác", KHÔNG còn
    phân biệt trước/sau khi Trưởng phòng Kế hoạch duyệt như trước).

    `strict=False` (dùng khi xóa theo tầng — xóa mẻ nấu/lọc/chiết kéo theo xóa từng dòng NVL
    đã dùng): nếu giao dịch ĐÃ được hoàn trước đó rồi thì coi là xong việc, trả về luôn thay vì
    báo lỗi — tránh chặn cứng không xóa được nếu 1 lần xóa trước đó bị lỗi dở dang giữa chừng
    (VD lỗi ở dòng NVL thứ 2 nhưng dòng thứ 1 đã hoàn kho + commit xong — services/warehouse.py::
    undo_issue tự commit riêng nên khi retry sẽ gặp lại dòng đã hoàn). Giữ `strict=True` (mặc
    định) cho nút "Hoàn tác" thao tác tay của người dùng (routers/warehouse.py::undo_issue) và
    luồng SỬA số lượng NVL (update_brew_material và tương đương Lọc/Chiết) — ở 2 chỗ đó gặp lại
    giao dịch đã hoàn thật sự là bất thường, cần báo cho người dùng biết.

    skip_perm_check=True: mọi lệnh gọi từ routers/brewing.py (thêm/sửa/xóa NVL dùng cho mẻ
    nấu/lọc/chiết, xóa mẻ theo tầng) — router đó đã tự gate bằng "batch.execute", không cần
    đòi thêm "warehouse.issue" (xem issue() ở trên, cùng lý do)."""
    if not skip_perm_check:
        require_perm(user, "warehouse.issue")
    mv = db.get(StockMovement, movement_id)
    if not mv:
        raise NotFoundError("Giao dịch không tồn tại.")
    if mv.movement_type != "issue" or mv.mode not in ("tu_do", "dieu_chuyen_nha_may"):
        raise DomainError("Chỉ hoàn lại được giao dịch xuất tự do hoặc điều chuyển sang nhà máy "
                          "khác (không áp dụng cho trả NCC/xuất theo đề nghị).")
    if mv.reversed:
        if not strict:
            return {"movement_id": mv.movement_id, "already_reversed": True}
        raise DomainError("Giao dịch này đã được hoàn lại trước đó.")
    if mv.mode == "dieu_chuyen_nha_may":
        require_role(user, Role.ADMIN)
        _guard_undo_factory_transfer(db, mv, user)
    # ts=mv.ts (rà soát 2026-12, lỗi #9) — xem docstring return_stock: không truyền sẽ mặc định
    # utcnow() thật, làm cặp xuất/hoàn trả không triệt tiêu nhau khi dựng lại tồn as-of cho các
    # mốc giữa ngày xuất GỐC (có thể đã khai lùi) và ngày bấm "Hoàn tác" thật.
    result = return_stock(db, mv.lot_id, mv.quantity, user, reason=f"Hoàn lại xuất kho (giao dịch {mv.movement_id})",
                          skip_perm_check=skip_perm_check, ts=mv.ts)
    mv.reversed = True
    new_mv = db.get(StockMovement, result["movement_id"])
    new_mv.reversal_of = mv.movement_id
    record_audit(db, entity_type="stock_movement", entity_id=mv.movement_id, action="undo_issue", actor=user)
    db.commit()
    return result


def delete_free_issue_history(db: Session, workshop: bool, user: User) -> dict:
    """Xóa lịch sử Xuất tự do (Kho phân xưởng nếu workshop=True, Kho công ty nếu False) —
    CHỈ ADMIN. Chỉ xóa các giao dịch xuất tự do THẬT SỰ tự do (không gắn với NVL đã dùng thật
    cho lô thành phẩm/lô lọc của pipeline "Mẻ sản xuất") — những dòng đó cũng dùng chung
    mode="tu_do" (xem services/batch_pipeline.py::add_pack_lot_material/add_filter_lot_material)
    nhưng đang bị batch_pack_lot_material_usage/batch_filter_lot_material_usage.movement_id
    tham chiếu, PHẢI giữ nguyên để không làm mất dấu vết NVL đã dùng thật cho sản xuất."""
    require_role(user, Role.ADMIN)
    used_ids = set()
    for cls in (BatchPackLotMaterialUsage, BatchFilterLotMaterialUsage):
        used_ids.update(row[0] for row in db.execute(
            select(cls.movement_id).where(cls.movement_id.isnot(None))).all())
    rows = db.execute(select(StockMovement).where(
        StockMovement.movement_type == "issue", StockMovement.mode == "tu_do")).scalars().all()
    target = [m for m in rows if m.movement_id not in used_ids
              and _is_workshop_location(m.location_from) == workshop]
    ids = {m.movement_id for m in target}
    if ids:
        # Xóa giao dịch "Hoàn lại" trỏ ngược (reversal_of) tới các dòng này trước — tự tham
        # chiếu nên phải xóa con trước cha. `ids` tích lũy theo lịch sử xuất tự do (đúng lúc cần
        # xóa nhiều NHẤT) — chia mẻ tránh vỡ trần 2100 tham số bind (memory item 18).
        for r in execute_in_chunks(db, lambda chunk: select(StockMovement).where(
                StockMovement.reversal_of.in_(chunk)), ids, scalars=True):
            db.delete(r)
        db.flush()
        for m in target:
            db.delete(m)
    record_audit(db, entity_type="stock_movement", entity_id="bulk", action="delete_free_issue_history",
                 actor=user, after={"scope": "phan_xuong" if workshop else "cong_ty", "count": len(target)})
    db.commit()
    return {"deleted": len(target)}


def delete_receipt_history(db: Session, user: User) -> dict:
    """Xóa lịch sử Nhập kho (Kho công ty) — CHỈ ADMIN. Chỉ xóa bản ghi sổ nhập
    (StockMovement movement_type="receipt"), KHÔNG đụng lô/tồn kho hiện tại — các lô đã tạo
    từ những lần nhập đó vẫn còn nguyên trong material_lot, chỉ mất dòng lịch sử ghi lại
    giao dịch nhập đó."""
    require_role(user, Role.ADMIN)
    rows = db.execute(select(StockMovement).where(StockMovement.movement_type == "receipt")).scalars().all()
    # Loại trừ các receipt-movement đang bị SangNgangRequest.receipt_movement_id tham chiếu (FK
    # NOT NULL/enforce trên MSSQL, gán lúc create_sang_ngang và giữ nguyên suốt vòng đời phiếu
    # pending/approved/rejected) — mirror cách delete_receipt() đơn lẻ đã xử lý: KHÔNG xóa thẳng,
    # giữ lại các dòng còn bị tham chiếu để không vỡ FK (audit 2026-10-04).
    referenced_ids = {r[0] for r in db.execute(
        select(SangNgangRequest.receipt_movement_id).where(
            SangNgangRequest.receipt_movement_id.isnot(None))).all()}
    rows = [m for m in rows if m.movement_id not in referenced_ids]
    count = len(rows)
    for m in rows:
        db.delete(m)
    record_audit(db, entity_type="stock_movement", entity_id="bulk", action="delete_receipt_history",
                 actor=user, after={"count": count})
    db.commit()
    return {"deleted": count}


def delete_request_history(db: Session, user: User) -> dict:
    """Xóa "Sổ xuất theo đề nghị" (các phiếu đề nghị nhận kho ĐÃ xử lý xong hết — không còn
    dòng nào ở trạng thái pending) — CHỈ ADMIN. Xóa phiếu + dòng + giao dịch StockMovement
    (mode="xuat_theo_de_nghi") gắn với phiếu đó. KHÔNG đụng phiếu còn dòng đang chờ xử lý
    (những phiếu đó vẫn hiện ở khối "đang chờ", không phải lịch sử)."""
    require_role(user, Role.ADMIN)
    all_requests = db.execute(select(MaterialRequest)).scalars().all()
    done = []
    for req in all_requests:
        lines = db.execute(select(MaterialRequestLine).where(
            MaterialRequestLine.request_id == req.request_id)).scalars().all()
        if lines and not any(l.status == "pending" for l in lines):
            done.append((req, lines))
    request_ids = [req.request_id for req, _ in done]
    if request_ids:
        # Liên kết trực tiếp qua StockMovement.request_id (khóa ngoại) thay vì so khớp chuỗi
        # `reason` — bền hơn nếu định dạng lý do từng bị sửa tay ở nơi khác. Phiếu cũ hơn (tạo
        # trước khi có cột này) không có request_id nên vẫn dự phòng khớp theo `reason` như trước.
        codes = [req.request_code for req, _ in done]
        xtdn = db.execute(select(StockMovement).where(StockMovement.mode == "xuat_theo_de_nghi")).scalars().all()
        to_delete = [m for m in xtdn if m.request_id in request_ids or (
            m.request_id is None and m.reason and
            any(m.reason.startswith(f"Xuất theo đề nghị {code}") for code in codes))]
        ids = {m.movement_id for m in to_delete}
        if ids:
            # Dọn StockMovement con có reversal_of trỏ ngược tới các dòng này TRƯỚC (tự tham
            # chiếu stock_movement.reversal_of -> stock_movement.movement_id, mirror
            # delete_free_issue_history) — VD 1 dòng "xuat_theo_de_nghi" từng fulfill ->
            # undo_fulfill_line (tạo StockMovement mode="dieu_chuyen" với reversal_of trỏ về
            # dòng này) -> fulfill lại: giao dịch "Hoàn tác" đó KHÔNG nằm trong `ids` (mode khác
            # "xuat_theo_de_nghi") nhưng vẫn phải xóa trước, nếu không sẽ vỡ FK (audit 2026-10-04).
            # ids/all_ids tích lũy theo lịch sử "xuất theo đề nghị" (đúng lúc cần xóa nhiều NHẤT)
            # — chia mẻ tránh vỡ trần 2100 tham số bind của SQL Server (memory item 18).
            reversal_children = execute_in_chunks(db, lambda chunk: select(StockMovement).where(
                StockMovement.reversal_of.in_(chunk)), ids, scalars=True)
            child_ids = {m.movement_id for m in reversal_children}
            for m in reversal_children:
                db.delete(m)
            db.flush()
            # Dọn GenealogyEdge.movement_id trỏ tới MỌI dòng sắp xóa (cả `ids` lẫn `child_ids` ở
            # trên) — _transfer_lot() ghi GenealogyEdge(source_event="transfer", movement_id=
            # mv.movement_id) mỗi khi giao dịch tách/gộp lô (rất phổ biến cho "xuất theo đề
            # nghị") — không dọn trước sẽ vỡ FK genealogy_edge.movement_id -> stock_movement.
            # movement_id trên SQL Server.
            all_ids = ids | child_ids
            for e in execute_in_chunks(db, lambda chunk: select(GenealogyEdge).where(
                    GenealogyEdge.movement_id.in_(chunk)), all_ids, scalars=True):
                db.delete(e)
            db.flush()
            for m in to_delete:
                db.delete(m)
            db.flush()
        for req, lines in done:
            for l in lines:
                db.delete(l)
            db.flush()
            db.delete(req)
    record_audit(db, entity_type="material_request", entity_id="bulk", action="delete_request_history",
                 actor=user, after={"count": len(done)})
    db.commit()
    return {"deleted": len(done)}


def list_movements(db: Session, movement_type: str = None, mode: str = None, limit: int = 200,
                   offset: int = 0, is_opening_balance: bool = None) -> list[StockMovement]:
    """Sổ giao dịch kho — dùng chung cho lịch sử xuất tự do / điều chuyển / trả NCC / xuất theo đề
    nghị. Có phân trang (limit tối đa 2000, offset) — sổ càng ngày càng dài nên không cho tải hết
    không giới hạn.
    is_opening_balance=True: chỉ lấy các lượt "Nhập tồn đầu" — nhận diện qua `reason` (receive()
    không có cột/flag is_opening_balance riêng ở StockMovement, chỉ ghi `reason` bắt đầu bằng
    "Nhập tồn đầu" cho cả 2 đường nhập tay và import Excel, xem receive()/import_opening_balance)."""
    limit = max(1, min(limit or 200, 2000))
    offset = max(0, offset or 0)
    stmt = select(StockMovement).order_by(StockMovement.ts.desc()).limit(limit).offset(offset)
    if movement_type:
        stmt = stmt.where(StockMovement.movement_type == movement_type)
    if mode:
        stmt = stmt.where(StockMovement.mode == mode)
    if is_opening_balance:
        stmt = stmt.where(StockMovement.reason.like("Nhập tồn đầu%"))
    return db.execute(stmt).scalars().all()


def workshop_usage_history(db: Session, limit: int = 200) -> list[dict]:
    """Lịch sử NVL xuất từ Kho phân xưởng đã dùng thật cho sản xuất — cho biết đúng công
    đoạn (Nấu/Lọc/Chiết của pipeline "Mẻ sản xuất"), lô, lô NVL của từng dòng đã gán (xem
    services/batch_pipeline.py::add_filter_lot_material/add_pack_lot_material và
    services/dispense.py::dispense/adjust_actual cho Nấu). Khác "Xuất tự do" (StockMovement
    mode="tu_do") chỉ ghi lý do dạng text tự do dùng chung cho cả xuất tay lẫn xuất dùng sản
    xuất — ở đây tra thẳng 3 nguồn (đã liên kết sẵn tới lô lọc/lô thành phẩm/mẻ nấu) nên có
    cấu trúc rõ ràng theo công đoạn/lô, không phải suy từ chuỗi lý do.

    Nấu dùng cơ chế khác 2 công đoạn kia (Dispense/DispenseLine, không có StockMovement.
    movement_id) nên tra actor trực tiếp từ Dispense.created_by thay vì qua StockMovement —
    yêu cầu người dùng 2026-09-14: "đưa vào màn hình này bao gồm cả xuất vật tư cho mẻ nấu"
    (trước đây chỉ có Lọc/Chiết).

    Nấu — KHÁC Lọc/Chiết (Sửa/Xóa ở đó XÓA HẲN dòng usage, không bao giờ để lại số âm) — "Sửa
    Thực tế"/"Xóa" ở Cấp liệu tạo THÊM dòng DispenseLine hoàn lại (SL âm) thay vì xóa dòng cũ,
    nên cùng 1 lô có thể xuất hiện nhiều dòng cộng/trừ qua lại. Màn này chỉ nhằm trả lời "vật tư
    nào ĐANG THẬT SỰ được gán cho mẻ/lô này" (không phải sổ giao dịch thô — sổ đó xem ở "Lịch sử
    cấp liệu"), nên GỘP NET theo (mẻ, mã vật tư, lô NVL) — lô nào đã hoàn hết về 0 (VD cấp nhầm
    rồi xóa) không còn hiện nữa, tránh hiểu nhầm "vẫn đang trừ kho" (yêu cầu người dùng
    2026-09-15). ts hiển thị = lần ghi/sửa GẦN NHẤT trong nhóm net đó.

    Mỗi dòng trả về CẢ 2 mốc thời gian (yêu cầu người dùng 2026-09-15): `ts` ("Ngày tạo" — giờ
    thao tác THẬT trên hệ thống, không sửa được) và `supply_date` ("Ngày cấp" — mốc HIỆU LỰC dùng
    để trừ tồn kho phân xưởng, có thể khai lùi ngày: batch.start_at cho Nấu, BatchPackLot.pack_date
    cho Chiết; Lọc không có khái niệm khai lùi ngày riêng nên `supply_date` = `ts`). `supply_date`
    chính là mốc `_nau_consume_as_of`/StockMovement.ts dùng để dựng lại "Tồn kho tính đến ngày X".

    Mỗi truy vấn con đã ORDER BY created_at DESC LIMIT limit trước khi gộp — vì kết quả cuối
    cùng chỉ lấy top `limit` bản ghi mới nhất trên cả 3 nguồn, top-limit của mỗi nguồn riêng
    lẻ chắc chắn phủ hết top-limit gộp, nên không cần tải hết cả 3 bảng vào bộ nhớ (gộp net của
    Nấu chỉ áp trong đúng cửa sổ `limit` bản ghi mới nhất đã tải — đủ cho mục đích "hoạt động gần
    đây", không phải sổ cái đầy đủ mọi thời điểm)."""
    # Trần hạ từ 5000 xuống 900 (2026-11-03): lot_ids.in_() bên dưới theo đúng `limit` dòng
    # consume — limit=5000 tự nó đã vượt trần 2100 tham số bind của SQL Server, vỡ ngay 1
    # request chứ không cần chờ dữ liệu tích lũy (memory item 18/DEPLOY-CONTRACT §2(H)). Mặc
    # định 200 không đổi (frontend không bao giờ truyền limit khác, xem app.js:7716).
    limit = max(1, min(limit or 200, 900))
    rows = []
    for u, filter_lot_code in db.execute(
            select(BatchFilterLotMaterialUsage, BatchFilterLot.filter_lot_code)
            .join(BatchFilterLot, BatchFilterLotMaterialUsage.filter_lot_id == BatchFilterLot.filter_lot_id)
            .order_by(BatchFilterLotMaterialUsage.created_at.desc()).limit(limit)).all():
        # Lọc không có mốc "hiệu lực" riêng khác giờ tạo — NVL luôn gán thẳng lúc thao tác thật,
        # không khai lùi ngày được (khác Nấu/Chiết) — "Ngày cấp" = "Ngày tạo" (yêu cầu người dùng
        # 2026-09-15: rà soát các công đoạn khác, bổ sung nếu thiếu — Lọc không thiếu, chỉ là
        # không có khái niệm khai lùi ngày).
        rows.append({"usage_id": u.usage_id, "ts": u.created_at, "supply_date": u.created_at,
                    "stage": "Lọc", "batch_label": f"Lô lọc {filter_lot_code}",
                    "material_name": u.material_name, "lot_code": u.lot_pm,
                    "quantity": u.quantity, "uom": u.uom, "movement_id": u.movement_id})
    for u, pack_lot_code, pack_date in db.execute(
            select(BatchPackLotMaterialUsage, BatchPackLot.pack_lot_code, BatchPackLot.pack_date)
            .join(BatchPackLot, BatchPackLotMaterialUsage.pack_lot_id == BatchPackLot.pack_lot_id)
            .order_by(BatchPackLotMaterialUsage.created_at.desc()).limit(limit)).all():
        # "Ngày cấp" = BatchPackLot.pack_date (mốc bắt đầu chiết, khai tay lúc tạo lô — mirror
        # BottleRecord.bottle_date, có thể KHÁC created_at thật).
        rows.append({"usage_id": u.usage_id, "ts": u.created_at, "supply_date": pack_date,
                    "stage": "Chiết", "batch_label": f"Lô thành phẩm {pack_lot_code}",
                    "material_name": u.material_name, "lot_code": u.lot_pm,
                    "quantity": u.quantity, "uom": u.uom, "movement_id": u.movement_id})
    mat_name_by_code = {m.code: m.name for m in db.execute(select(Material)).scalars().all()}
    # Nấu — số lượng LUÔN lấy từ GenealogyEdge(relation=consume, to_type="batch"), KHÔNG phải
    # tổng DispenseLine — mirror đúng cách bom.compare_batch đã sửa (2026-09-15): edge là nguồn
    # DUY NHẤT đúng luôn dù tiêu thụ qua dispense()/backflush()/adjust_actual (có DispenseLine)
    # HAY qua endpoint "Tiêu thụ lô" trực tiếp (routers/batches.py::consume_lot — KHÔNG tạo
    # DispenseLine). Trước đây màn này chỉ quét DispenseLine nên vật tư tiêu thụ qua "Tiêu thụ
    # lô" trực tiếp biến mất khỏi "Lịch sử xuất dùng NVL" dù đã trừ tồn/tính vào Thực tế đúng
    # (bug thực tế 2026-09-16: "kho phân xưởng không thấy lịch sử dùng NVL gạo dù cấp liệu đã
    # tính vào và tồn kho đã trừ" — gạo được cấp qua "Tiêu thụ lô" trực tiếp cho mẻ 2352).
    # edge.quantity LUÔN NET (adjust_actual nhánh hoàn lại trừ thẳng vào edge, xoá cạnh nếu về 0)
    # nên CỘNG DỒN nhiều cạnh cùng (mẻ, vật tư, lô) là đúng (VD cấp 2 đợt riêng từ cùng 1 lô).
    consume_rows = db.execute(
        select(GenealogyEdge, BatchExecution.batch_id, BatchExecution.batch_code, BatchExecution.start_at)
        .join(BatchExecution, GenealogyEdge.to_id == BatchExecution.batch_id)
        .where(GenealogyEdge.to_type == "batch", GenealogyEdge.from_type == "lot",
              GenealogyEdge.relation == GenealogyRelation.CONSUME.value)
        .order_by(GenealogyEdge.event_time.desc()).limit(limit)).all()
    lot_ids = {e.from_id for e, *_ in consume_rows}
    lots_by_id = {l.lot_id: l for l in db.execute(select(MaterialLot).where(
        MaterialLot.lot_id.in_(lot_ids))).scalars().all()} if lot_ids else {}
    nau_agg: dict[tuple, dict] = {}
    for e, batch_id, batch_code, batch_start_at in consume_rows:
        lot = lots_by_id.get(e.from_id)
        if not lot or not e.quantity:
            continue
        code = bom.material_code_for_lot(db, lot)
        key = (batch_id, code, lot.lot_code)
        agg = nau_agg.setdefault(key, {"qty": 0.0, "ts": e.event_time, "batch_code": batch_code,
                                       # "Ngày cấp" = batch.start_at (ngày mẻ THỰC SỰ bắt đầu nấu,
                                       # có thể khai lùi ngày) — CHÍNH LÀ mốc đã dùng để trừ tồn
                                       # kho phân xưởng "tính đến ngày" (xem _nau_consume_as_of).
                                       "supply_date": batch_start_at,
                                       "actor": None, "uom": lot.uom, "usage_id": e.edge_id})
        agg["qty"] = round(agg["qty"] + e.quantity, 4)
        if e.event_time > agg["ts"]:
            agg["ts"] = e.event_time
            agg["usage_id"] = e.edge_id
    # DispenseLine (chỉ tồn tại khi tiêu thụ đi qua dispense()/backflush()/adjust_actual) —
    # dùng để lấy actor + "Ngày tạo" chính xác hơn event_time khi có (GenealogyEdge không lưu
    # actor), KHÔNG dùng để tính số lượng nữa (tránh double-count với genealogy ở trên).
    for dl, batch_id, dispensed_by in db.execute(
            select(DispenseLine, Dispense.batch_id, Dispense.created_by)
            .join(Dispense, DispenseLine.dispense_id == Dispense.dispense_id)
            .order_by(DispenseLine.created_at.desc()).limit(limit)).all():
        agg = nau_agg.get((batch_id, dl.material_code, dl.lot_code))
        if not agg:
            continue
        if agg["actor"] is None or dl.created_at > agg["ts"]:
            agg["ts"] = max(agg["ts"], dl.created_at)
            agg["actor"] = dispensed_by
    for (batch_id, material_code, lot_code), agg in nau_agg.items():
        if agg["qty"] <= 1e-9:
            continue
        rows.append({"usage_id": agg["usage_id"], "ts": agg["ts"], "supply_date": agg["supply_date"],
                    "stage": "Nấu", "batch_label": f"Mẻ nấu {agg['batch_code']}",
                    "material_name": mat_name_by_code.get(material_code, material_code),
                    "lot_code": lot_code, "quantity": agg["qty"], "uom": agg["uom"],
                    "movement_id": None, "actor": agg["actor"]})

    movement_ids = [r["movement_id"] for r in rows if r["movement_id"]]
    actor_by_id = dict(db.execute(select(StockMovement.movement_id, StockMovement.actor)
                                  .where(StockMovement.movement_id.in_(movement_ids))).all()) if movement_ids else {}
    for r in rows:
        mid = r.pop("movement_id", None)
        if mid:
            r["actor"] = actor_by_id.get(mid)

    rows.sort(key=lambda r: r["ts"], reverse=True)
    return rows[:limit]


# ---- Kiểm kê định kỳ (cycle count): đối chiếu tồn hệ thống vs tồn thực tế ----

def _count_line_dict(line: StockCountLine, mat_by_id: dict, lot_by_id: dict) -> dict:
    mat = mat_by_id.get(line.material_id)
    lot = lot_by_id.get(line.lot_id)
    variance = None if line.counted_qty is None else round(line.counted_qty - line.system_qty, 4)
    return {"line_id": line.line_id, "material_id": line.material_id,
            "material_code": mat.code if mat else None, "material_name": mat.name if mat else None,
            "lot_id": line.lot_id, "lot_code": lot.lot_code if lot else None,
            "location": lot.location if lot else None,
            "system_qty": round(line.system_qty, 4),
            "counted_qty": round(line.counted_qty, 4) if line.counted_qty is not None else None,
            "variance": variance, "uom": line.uom, "note": line.note}


def _count_dict(db: Session, count: StockCount) -> dict:
    lines = db.execute(select(StockCountLine).where(StockCountLine.count_id == count.count_id)).scalars().all()
    mat_by_id = {m.material_id: m for m in db.execute(select(Material)).scalars().all()}
    lot_by_id = {l.lot_id: l for l in db.execute(select(MaterialLot)).scalars().all()}
    line_dicts = [_count_line_dict(l, mat_by_id, lot_by_id) for l in lines]
    return {"count_id": count.count_id, "count_code": count.count_code, "location": count.location,
            "start_date": count.start_date, "end_date": count.end_date,
            "note": count.note, "status": count.status, "created_by": count.created_by,
            "created_at": count.created_at, "posted_by": count.posted_by, "posted_at": count.posted_at,
            "approved_by": count.approved_by, "approved_at": count.approved_at,
            "can_undo": count.status == "posted" and not count.approved_by,
            "can_approve": count.status == "posted" and not count.approved_by,
            "lines": line_dicts,
            "variance_count": sum(1 for l in line_dicts if l["variance"])}


def create_count(db: Session, location: Optional[str], user: User, note: str = None,
                 start_date=None, end_date=None) -> dict:
    """Tạo phiếu kiểm kê: chụp (snapshot) tồn hệ thống hiện tại của mọi lô còn tồn tại 1 kho
    (hoặc toàn bộ nếu không lọc theo kho) thành các dòng StockCountLine — nhân viên điền
    counted_qty sau, không sửa được system_qty (đây là mốc đối chiếu tại thời điểm tạo phiếu).
    start_date/end_date là kỳ kiểm kê thực tế khai báo tay (khác created_at/posted_at)."""
    require_perm(user, "warehouse.receive")
    _assert_location_scope(user, location)
    stmt = select(MaterialLot).where(MaterialLot.material_id.isnot(None), MaterialLot.quantity != 0)
    loc_matches = _asof_loc_matcher(location)
    lots = [l for l in db.execute(stmt).scalars().all() if loc_matches(l.location)]
    if not lots:
        raise DomainError("Không có lô nào đang tồn tại kho này để kiểm kê.")
    stamp = f"{utcnow():%y%m%d}-{new_id()[:4].upper()}"
    count = StockCount(count_id=new_id(), count_code=f"KK-{stamp}", location=location, note=note,
                       start_date=start_date, end_date=end_date,
                       status="draft", created_by=user.username, created_at=utcnow())
    db.add(count)
    db.flush()
    for lot in lots:
        db.add(StockCountLine(line_id=new_id(), count_id=count.count_id, material_id=lot.material_id,
                              lot_id=lot.lot_id, system_qty=lot.quantity, uom=lot.uom))
    record_audit(db, entity_type="stock_count", entity_id=count.count_id, action="create", actor=user,
                after={"count_code": count.count_code, "location": location, "line_count": len(lots)})
    db.commit()
    return _count_dict(db, count)


def list_counts(db: Session, status: str = None, limit: int = 500, offset: int = 0) -> list[dict]:
    """Có phân trang (mặc định 500, tối đa 900). Đếm số dòng theo 1 truy vấn GROUP BY duy
    nhất thay vì 1 truy vấn COUNT riêng cho mỗi phiếu kiểm kê (N+1) như trước.

    Trần hạ từ 5000 xuống 900 (2026-11-03): `StockCountLine.count_id.in_(count_ids)` bên dưới
    theo đúng `limit` phiếu — limit=5000 tự nó đã vượt trần 2100 tham số bind của SQL Server, vỡ
    ngay 1 request chứ không cần chờ dữ liệu tích lũy (memory item 18/DEPLOY-CONTRACT §2(H)).
    Xác nhận không có nơi nào ở frontend truyền limit khác mặc định (app.js:7374)."""
    limit = max(1, min(limit or 500, 900))
    offset = max(0, offset or 0)
    stmt = select(StockCount).order_by(StockCount.created_at.desc()).limit(limit).offset(offset)
    if status:
        stmt = stmt.where(StockCount.status == status)
    counts = db.execute(stmt).scalars().all()
    count_ids = [c.count_id for c in counts]
    line_counts = dict(db.execute(
        select(StockCountLine.count_id, func.count())
        .where(StockCountLine.count_id.in_(count_ids))
        .group_by(StockCountLine.count_id)).all()) if count_ids else {}
    out = []
    for c in counts:
        n_lines = line_counts.get(c.count_id, 0)
        out.append({"count_id": c.count_id, "count_code": c.count_code, "location": c.location,
                    "start_date": c.start_date, "end_date": c.end_date,
                    "status": c.status, "created_by": c.created_by, "created_at": c.created_at,
                    "posted_by": c.posted_by, "posted_at": c.posted_at, "line_count": n_lines,
                    "approved_by": c.approved_by, "approved_at": c.approved_at,
                    "can_undo": c.status == "posted" and not c.approved_by,
                    "can_approve": c.status == "posted" and not c.approved_by})
    return out


def _get_count(db: Session, count_id: str) -> StockCount:
    count = db.get(StockCount, count_id)
    if not count:
        raise NotFoundError("Phiếu kiểm kê không tồn tại.")
    return count


def get_count(db: Session, count_id: str) -> dict:
    return _count_dict(db, _get_count(db, count_id))


def update_count_lines(db: Session, count_id: str, lines: list[dict], user: User) -> dict:
    """Điền/sửa số lượng đếm thực tế cho từng dòng — chỉ áp dụng khi phiếu còn ở trạng thái
    draft (đã post thì số liệu chốt, không sửa được nữa)."""
    require_perm(user, "warehouse.receive")
    count = _get_count(db, count_id)
    _assert_location_scope(user, count.location)
    if count.status != "draft":
        raise DomainError("Phiếu kiểm kê đã chốt (posted) — không thể sửa số liệu.")
    by_id = {l.line_id: l for l in db.execute(select(StockCountLine)
                                              .where(StockCountLine.count_id == count_id)).scalars().all()}
    for payload in lines:
        line = by_id.get(payload.get("line_id"))
        if not line:
            continue
        if "counted_qty" in payload:
            line.counted_qty = None if payload["counted_qty"] is None else float(payload["counted_qty"])
        if "note" in payload:
            line.note = payload["note"]
    db.commit()
    return _count_dict(db, count)


def _adjust_loc_kwargs(location: str, increase: bool) -> dict:
    """location_from/location_to cho StockMovement("adjust") (Kiểm kê định kỳ) — CHỈ set 1 trong
    2 field (không set cả 2 như trước), mirror đúng quy ước receipt (chỉ location_to)/issue (chỉ
    location_from): location_to-only = TĂNG, location_from-only = GIẢM. Nhờ vậy
    _material_balances_as_of/_lot_balances_as_of/stock_card suy được dấu chênh lệch thay vì phải
    bỏ qua hẳn (rà soát 2026-10-11, theo yêu cầu người dùng — trước đây set CẢ 2 field cùng giá
    trị, không mang thông tin gì vì location không đổi do kiểm kê không chuyển kho).

    Dữ liệu CŨ (ghi trước fix này) vẫn có cả 2 field cùng giá trị — các hàm đọc coi trường hợp
    "cả 2 field cùng có giá trị" là KHÔNG XÁC ĐỊNH (ambiguous) và tiếp tục bỏ qua y hệt hành vi
    trước đây, không hồi tố/suy diễn sai cho dữ liệu lịch sử đã lưu theo quy ước cũ."""
    return {"location_to": location} if increase else {"location_from": location}


def post_count(db: Session, count_id: str, user: User) -> dict:
    """Chốt phiếu kiểm kê: với mỗi dòng đã điền counted_qty và có lệch so với system_qty, ghi
    1 StockMovement(movement_type="adjust") làm sổ cái rồi CỘNG delta (counted_qty - system_qty)
    vào MaterialLot.quantity HIỆN TẠI qua _adjust_lot_quantity_atomic() — KHÔNG ghi đè thẳng
    = counted_qty (rà soát 2026-12, lỗi #5: ghi đè sẽ xóa mất mọi phiếu nhập/xuất/điều chuyển
    THẬT xảy ra giữa lúc tạo phiếu kiểm kê và lúc chốt, tạo tồn ảo). "adjust" có sign=0 trong
    received/issued aggregation (services/warehouse.py::inventory_report) nên không làm lệch
    báo cáo nhập/xuất trong kỳ. Dấu TĂNG/GIẢM của mỗi lượt vẫn được ghi lại qua location_from/
    location_to (xem _adjust_loc_kwargs) để các báo cáo as-of/Thẻ kho dựng lại đúng, dù không
    tính vào báo cáo nhập/xuất trong kỳ."""
    require_perm(user, "warehouse.receive")
    count = _get_count(db, count_id)
    _assert_location_scope(user, count.location)
    if count.status != "draft":
        raise DomainError("Phiếu kiểm kê này đã được chốt trước đó.")
    lines = db.execute(select(StockCountLine).where(StockCountLine.count_id == count_id)).scalars().all()
    entered = [l for l in lines if l.counted_qty is not None]
    if not entered:
        raise DomainError("Chưa nhập số liệu đếm thực tế cho dòng nào — không thể chốt phiếu.")
    adjustments = []
    for line in entered:
        diff = round(line.counted_qty - line.system_qty, 4)
        if diff == 0:
            continue
        lot = db.execute(lock_for_update(select(MaterialLot).where(
            MaterialLot.lot_id == line.lot_id), MaterialLot)).scalar_one_or_none()
        if not lot:
            continue
        # system_qty chỉ là ảnh chụp tồn lúc TẠO phiếu (create_count) — không khóa lô trong suốt
        # thời gian đếm thực tế (có thể kéo dài nhiều ngày), nên 1 phiếu nhập/xuất/điều chuyển
        # THẬT hoàn toàn có thể xảy ra trên lô này sau đó. Vẫn KHÔNG chặn chốt phiếu (chưa có cơ
        # chế hủy phiếu kiểm kê draft để làm lại nếu bị chặn ở đây) — chỉ đánh dấu rõ trong lý do
        # StockMovement + kết quả trả về để người duyệt biết mà đối chiếu thủ công. Nhưng KHÁC
        # trước: diff giờ được CỘNG vào tồn hiện tại (_adjust_lot_quantity_atomic bên dưới) thay
        # vì ghi đè = counted_qty, nên phiếu thật xảy ra trong lúc đếm không còn bị "nuốt" mất
        # (rà soát 2026-12, lỗi #5).
        interim_moves = db.execute(select(func.count()).select_from(StockMovement).where(
            StockMovement.lot_id == line.lot_id, StockMovement.movement_type != "adjust",
            StockMovement.created_at > count.created_at)).scalar_one()
        warn = (f" (⚠ có {interim_moves} phiếu nhập/xuất/điều chuyển khác xảy ra SAU khi lập "
                "phiếu kiểm kê — đối chiếu lại thủ công)" if interim_moves else "")
        _move(db, "adjust", lot, abs(diff), user,
              reason=f"Kiểm kê {count.count_code}: hệ thống {line.system_qty}{lot.uom} → thực tế {line.counted_qty}{lot.uom}{warn}",
              **_adjust_loc_kwargs(lot.location, diff > 0))
        lot = _adjust_lot_quantity_atomic(db, lot.lot_id, diff)
        adjustments.append({"lot_code": lot.lot_code, "system_qty": line.system_qty,
                            "counted_qty": line.counted_qty, "variance": diff,
                            "interim_movements": interim_moves})
    count.status = "posted"
    count.posted_by = user.username
    count.posted_at = utcnow()
    record_audit(db, entity_type="stock_count", entity_id=count.count_id, action="post", actor=user,
                after={"count_code": count.count_code, "adjustments": adjustments})
    db.commit()
    return _count_dict(db, count)


def approve_count(db: Session, count_id: str, user: User) -> dict:
    """Duyệt phiếu kiểm kê đã chốt (Quản đốc phân xưởng sản xuất, hoặc bất kỳ chức danh nào
    được admin cấp quyền warehouse.count_approve qua Tài khoản — trước đây gate cứng theo
    role supervisor/qa/engineer/admin, không cấu hình được). Chỉ là xác nhận đã xem/đồng ý,
    KHÔNG đổi lại số liệu tồn kho (đã điều chỉnh xong lúc post_count). Một khi đã duyệt thì
    khóa hẳn, không cho hoàn tác nữa (xem undo_count)."""
    require_perm(user, "warehouse.count_approve")
    count = _get_count(db, count_id)
    _assert_location_scope(user, count.location)
    if count.status != "posted":
        raise DomainError("Chỉ có thể duyệt phiếu đã chốt (posted).")
    if count.approved_by:
        raise DomainError("Phiếu kiểm kê này đã được duyệt trước đó.")
    count.approved_by = user.username
    count.approved_at = utcnow()
    record_audit(db, entity_type="stock_count", entity_id=count.count_id, action="approve", actor=user,
                after={"count_code": count.count_code})
    db.commit()
    return _count_dict(db, count)


def undo_count(db: Session, count_id: str, user: User) -> dict:
    """Hoàn tác phiếu kiểm kê đã chốt (posted) nhưng CHƯA được duyệt — TRỪ LẠI đúng delta (diff =
    counted_qty - system_qty) mà post_count đã cộng, qua _adjust_lot_quantity_atomic(), KHÔNG
    ghi đè thẳng quantity = system_qty gốc (rà soát 2026-12, lỗi #5: nếu giữa lúc tạo phiếu và
    lúc chốt đã có phiếu thật xen giữa — đúng khoảng hở post_count cảnh báo — thì system_qty gốc
    tự nó cũng không còn khớp tồn thật tại thời điểm chốt nữa; hoàn tác phải lùi đúng phần vừa
    cộng, không nhảy thẳng về mốc snapshot cũ). Ghi thêm 1 StockMovement("adjust") đối ứng làm sổ
    cái, rồi đưa phiếu về draft để sửa/chốt lại. Bị chặn nếu đã duyệt (approved_by) — duyệt là
    mốc khóa chặn cuối cùng, không hoàn tác được nữa."""
    require_perm(user, "warehouse.receive")
    count = _get_count(db, count_id)
    _assert_location_scope(user, count.location)
    if count.status != "posted":
        raise DomainError("Chỉ có thể hoàn tác phiếu đã chốt (posted).")
    if count.approved_by:
        raise DomainError("Phiếu kiểm kê này đã được duyệt — không thể hoàn tác.")
    # Chốt NGUYÊN TỬ posted->draft NGAY TRƯỚC khi trừ lại tồn cho từng lô (rà soát 2026-12, lỗi
    # #10 "ultrareview"): check "count.status" ở trên chỉ đọc thường — with_for_update() KHÔNG
    # khóa thật trên dialect SQL Server (xem _lock_lot/_adjust_lot_quantity_atomic, lỗi #1) nên
    # không dùng được — thay bằng 1 UPDATE nguyên tử WHERE status='posted', kiểm rowcount. Dù mỗi
    # lần trừ từng lô tự nó đã atomic (lỗi #5), 2 lần bấm "Hoàn tác" gần như đồng thời vẫn có thể
    # CÙNG tính lại `diff` rồi CÙNG trừ — chốt claim ở cấp phiếu mới chặn được lần gọi thứ 2 TRƯỚC
    # khi vào vòng lặp. Giữ `posted_at` CŨ lại (dùng cho check "interim" bên dưới) vì claim đã
    # xóa posted_at trên `count` ngay sau đây.
    posted_at_before = count.posted_at
    claimed = db.execute(
        update(StockCount)
        .where(StockCount.count_id == count_id, StockCount.status == "posted")
        .values(status="draft", posted_by=None, posted_at=None)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        raise DomainError("Phiếu kiểm kê này vừa được xử lý bởi 1 thao tác khác gần như đồng thời.")
    count.status, count.posted_by, count.posted_at = "draft", None, None
    lines = db.execute(select(StockCountLine).where(StockCountLine.count_id == count_id)).scalars().all()
    reverted = []
    for line in lines:
        if line.counted_qty is None:
            continue
        diff = round(line.counted_qty - line.system_qty, 4)
        if diff == 0:
            continue
        lot = db.execute(lock_for_update(select(MaterialLot).where(
            MaterialLot.lot_id == line.lot_id), MaterialLot)).scalar_one_or_none()
        if not lot:
            continue
        # Chặn nếu có phiếu nhập/xuất/điều chuyển THẬT nào xảy ra SAU khi chốt phiếu kiểm kê
        # (post_count) cho lô này — trước đây post_count chỉ CẢNH BÁO (không chặn chốt) đúng
        # trường hợp này, nhưng HOÀN TÁC lại ghi đè thẳng lot.quantity về system_qty cũ, sẽ xóa
        # mất giao dịch thật đó khỏi tồn kho (yêu cầu người dùng 2026-09-21: "đã dùng rồi thì
        # không thể hoàn tác").
        interim = db.execute(select(func.count()).select_from(StockMovement).where(
            StockMovement.lot_id == line.lot_id, StockMovement.movement_type != "adjust",
            StockMovement.created_at > posted_at_before)).scalar_one()
        if interim:
            raise DomainError(
                f"Lô {lot.lot_code} đã có {interim} phiếu nhập/xuất/điều chuyển thật xảy ra sau "
                "khi chốt phiếu kiểm kê này — không thể hoàn tác.")
        _move(db, "adjust", lot, abs(diff), user,
              reason=f"Hoàn tác kiểm kê {count.count_code}: thực tế {line.counted_qty}{lot.uom} → hệ thống {line.system_qty}{lot.uom}",
              **_adjust_loc_kwargs(lot.location, diff < 0))
        lot = _adjust_lot_quantity_atomic(db, lot.lot_id, -diff)
        reverted.append({"lot_code": lot.lot_code, "restored_qty": lot.quantity})
    # count.status/posted_by/posted_at đã chốt nguyên tử ở trên (lỗi #10) — không gán lại.
    record_audit(db, entity_type="stock_count", entity_id=count.count_id, action="undo", actor=user,
                before={"count_code": count.count_code}, after={"reverted": reverted})
    db.commit()
    return _count_dict(db, count)
