"""WMS thành phẩm: build pallet (gồm case), putaway/move/ship theo vị trí, tồn theo
vị trí, phân giải barcode pallet/case (cho đầu đọc cầm tay / kiosk)."""

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from ..audit import record_audit
from ..common import lock_for_update, new_id, utcnow
from ..errors import DomainError, NotFoundError
from ..models.master import FinishedProduct
from ..models.wms import Case, Pallet, WmsLocation
from ..security import User, require_perm


_IN_CHUNK = 900   # < 2100 (giới hạn tham số bind của SQL Server), chừa chỗ cho tham số khác


def _scalars_in_chunks(db: Session, stmt_for, values) -> list:
    """Chạy `stmt_for(chunk)` theo từng mẻ ≤ _IN_CHUNK rồi gộp kết quả.

    SQL Server giới hạn 2100 THAM SỐ BIND cho 1 câu lệnh; `col.in_(danh_sách)` sinh 1 tham số
    cho mỗi phần tử, nên danh sách dài làm pyodbc báo "07002 COUNT field incorrect or syntax
    error" → 500 (SQLite/Postgres không có giới hạn này nên không lộ khi test). Kho TP có 4737
    pallet (2026-10-07) nên `Case.pallet_id.in_(pallet_ids)` vỡ ngay khi mở màn Kho TP (WMS).
    """
    out = []
    vals = list(values)
    for i in range(0, len(vals), _IN_CHUNK):
        out.extend(db.execute(stmt_for(vals[i:i + _IN_CHUNK])).scalars().all())
    return out


def _product_name_by_code(db: Session) -> dict:
    """`Pallet.product` lưu CODE của FinishedProduct (chuỗi tự do, không FK) — tra tên thật để
    hiển thị (yêu cầu người dùng 2026-09-20: "thêm cả tên của SKU vào cho tôi"), không đổi
    Pallet.product vì nhiều nơi khác đã dùng nó làm mã hiển thị/tham chiếu genealogy."""
    return dict(db.execute(select(FinishedProduct.code, FinishedProduct.name)).all())


def list_locations(db: Session) -> list:
    locs = db.execute(select(WmsLocation).order_by(WmsLocation.code)).scalars().all()
    counts = dict(db.execute(
        select(Pallet.location_id, func.count(Pallet.pallet_id))
        .where(Pallet.status == "stored").group_by(Pallet.location_id)).all())
    return [{"loc_id": l.loc_id, "code": l.code, "name": l.name, "zone": l.zone, "kind": l.kind,
             "capacity": l.capacity, "active": l.active, "used": counts.get(l.loc_id, 0)} for l in locs]


def create_location(db: Session, payload: dict) -> WmsLocation:
    loc = WmsLocation(loc_id=new_id(), **payload)
    db.add(loc)
    db.commit()
    db.refresh(loc)
    return loc


def update_location(db: Session, loc_id: str, payload: dict) -> WmsLocation:
    loc = db.get(WmsLocation, loc_id)
    if not loc:
        raise NotFoundError("Vị trí không tồn tại.")
    for k, v in payload.items():
        if v is not None:
            setattr(loc, k, v)
    db.commit()
    db.refresh(loc)
    return loc


def delete_location(db: Session, loc_id: str) -> None:
    loc = db.get(WmsLocation, loc_id)
    if not loc:
        raise NotFoundError("Vị trí không tồn tại.")
    used = db.execute(select(func.count(Pallet.pallet_id)).where(
        Pallet.location_id == loc_id, Pallet.status == "stored")).scalar() or 0
    if used:
        raise DomainError(f"Vị trí {loc.code} đang chứa {used} pallet — không thể xóa.")
    db.delete(loc)
    db.commit()


def summary(db: Session) -> dict:
    """Tổng hợp toàn kho: số vị trí + sức chứa, tổng pallet (theo trạng thái), case/units."""
    locs = db.execute(select(WmsLocation)).scalars().all()
    capacity = sum(l.capacity for l in locs)
    # GROUP BY status (như list_locations() đã làm đúng) thay vì tải TOÀN BỘ bảng Pallet vào
    # Python rồi đếm bằng vòng lặp (audit code 2026-10-04 — tốn bộ nhớ/thời gian khi bảng lớn).
    by_status = dict(db.execute(
        select(Pallet.status, func.count()).group_by(Pallet.status)).all())
    pallets_total = sum(by_status.values())
    pallets_stored = by_status.get("stored", 0)
    cases = db.execute(select(func.count(Case.case_id))).scalar() or 0
    units = db.execute(select(func.coalesce(func.sum(Case.units), 0))).scalar() or 0
    return {"locations": len(locs), "capacity_pallets": capacity,
            "pallets_total": pallets_total, "pallets_stored": pallets_stored,
            "fill_pct": round(pallets_stored / capacity * 100, 1) if capacity else 0.0,
            "by_status": by_status, "cases": cases, "units": int(units)}


def list_pallets(db: Session, status: str = None, lot_code: str = None, limit: int = 500) -> list:
    stmt = select(Pallet).order_by(Pallet.created_at.desc())
    if status:
        stmt = stmt.where(Pallet.status == status)
    if lot_code:
        # Lọc riêng pallet của 1 lô thành phẩm (Pallet.lot_code = BatchPackLot.lot_no/pack_lot_code,
        # KHÔNG phải FK) — dùng ở trang chi tiết Lô thành phẩm để tóm tắt "đã đóng bao nhiêu pallet
        # theo từng số vỉ/pallet", tránh phải tải TOÀN BỘ pallet trong kho mỗi lần xem 1 lô.
        stmt = stmt.where(Pallet.lot_code == lot_code)
    # `limit` (mặc định 500, mirror đúng quy ước GET /lots — truyền 0/None để bỏ giới hạn): màn
    # "Bao bì" gọi KHÔNG lọc gì cả để hiện bảng tìm-kiếm-tại-chỗ, trước đây kéo nguyên MỌI pallet
    # từng tạo (sự cố thực tế 2026-11-28, khảo sát hiệu năng toàn app: 1,2MB, 6,6 giây, càng
    # phình to theo thời gian) — giới hạn mặc định không áp dụng khi đã lọc theo `lot_code` (1 lô
    # không bao giờ có hàng trăm pallet, không cần giới hạn thêm).
    if limit and not lot_code:
        stmt = stmt.limit(limit)
    out = []
    loc_by = {l.loc_id: l for l in db.execute(select(WmsLocation)).scalars().all()}
    product_name_by = _product_name_by_code(db)
    pallets = db.execute(stmt).scalars().all()
    # KHÔNG còn tải bảng Case ở đây — trước đó gộp 1 câu IN(...) cho TẤT CẢ pallet (audit
    # 2026-10-04, tự nó đã hết N+1), nhưng vẫn phải tải TOÀN BỘ dòng Case (hàng trăm nghìn dòng
    # khi kho đã tích luỹ nhiều pallet) chỉ để tính `total_units`/`cases` — 2 trường KHÔNG CÒN
    # NƠI NÀO DÙNG nữa (frontend chỉ đọc case_count/units_per_case, xem app.js's showBatchPackLot
    # + VIEWS.wms's palletRows) từ khi sửa lỗi hiển thị "Vỉ bị nhân khống theo pack_size"
    # (2026-10-07) — đây chính là nguyên nhân "Kho TP (WMS)" tải chậm trên production (phát hiện
    # 2026-10-08, màn Kho TP gọi /wms/pallets KHÔNG lọc, kéo hết Case của mọi pallet trong kho).
    # case_count (số case/thùng THẬT, lưu sẵn trên Pallet) đã đủ cho mọi màn hình hiện có.
    # Bỏ hẳn query này cũng loại luôn rủi ro vượt 2100 tham số bind của SQL Server mà bản chunk
    # trước đó (hotfix 2026-10-07, _scalars_in_chunks) phải xử lý — xem DEPLOY-CONTRACT §2(H).
    # _scalars_in_chunks vẫn dùng ở list_lots (Pallet.lot_code.in_), KHÔNG xoá.
    for p in pallets:
        loc = loc_by.get(p.location_id)
        out.append({"pallet_id": p.pallet_id, "pallet_code": p.pallet_code, "product": p.product,
                    "product_name": product_name_by.get(p.product),
                    "lot_code": p.lot_code, "case_count": p.case_count, "units_per_case": p.units_per_case,
                    "status": p.status, "source": p.source,
                    "location": loc.code if loc else None, "created_by": p.created_by,
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                    "shipped_at": p.shipped_at.isoformat() if p.shipped_at else None})
    return out


def list_lots(db: Session) -> list:
    """Tổng hợp theo Lô TP (lot_code) — nhiều pallet (mỗi pallet 1 mã SSCC riêng theo chuẩn GS1)
    có thể cùng chung 1 lot_code (1 lô sản xuất). Dùng để chọn CẢ LÔ xuất 1 lần thay vì từng
    pallet (yêu cầu người dùng 2026-09-20: "có thể cho chọn cả lô để xuất... báo lô đó có tổng
    bao nhiêu pallet, tổng bao nhiêu vỉ"). Chỉ liệt kê lô CÒN pallet chưa xuất — lô đã xuất hết
    không còn gì để chọn xuất tiếp."""
    pallets = db.execute(select(Pallet).where(
        Pallet.lot_code.isnot(None), Pallet.status != "shipped")).scalars().all()
    by_lot: dict[str, list[Pallet]] = {}
    for p in pallets:
        by_lot.setdefault(p.lot_code, []).append(p)
    # Pallet ĐÃ xuất cùng lô (nếu có) — 1 lô có thể đóng pallet làm NHIỀU LẦN/nhiều đợt, có đợt
    # đã xuất trước rồi (yêu cầu người dùng 2026-09-20: "1 lô có thể đóng pallet làm nhiều lần").
    # Dùng để: (1) hiển thị "ngày xuất gần nhất" dù lô còn pallet chưa xuất khác, (2) tính
    # "Tổng SL" LŨY KẾ toàn bộ lô (kể cả phần đã xuất) — phân biệt với "Còn tồn chưa xuất" (chỉ
    # tính phần CHƯA xuất, vẫn dùng để xuất cả lô, KHÔNG đổi để không ảnh hưởng số lượng thật sự
    # được xuất khi bấm "Xuất...").
    #
    # Đơn vị hiển thị là SỐ CASE (pallet.case_count), KHÔNG phải số lon/vỉ (yêu cầu người dùng
    # 2026-09-20: "phải là số case, không cần hiển thị số lon, hay chai gì cả") — vì units_per_case
    # tùy SKU (lon/vỉ/đơn vị khác), còn case_count là số case/thùng thật, không mơ hồ theo SKU.
    shipped_by_lot: dict[str, list[Pallet]] = {}
    if by_lot:
        shipped = _scalars_in_chunks(
            db, lambda codes: select(Pallet).where(
                Pallet.lot_code.in_(codes), Pallet.status == "shipped"),
            by_lot.keys())
        for p in shipped:
            shipped_by_lot.setdefault(p.lot_code, []).append(p)
    product_name_by = _product_name_by_code(db)
    out = []
    for lot_code, plist in by_lot.items():
        total_cases = sum(p.case_count for p in plist)
        by_status: dict[str, int] = {}
        for p in plist:
            by_status[p.status] = by_status.get(p.status, 0) + 1
        stocked_dates = [p.created_at for p in plist if p.created_at]
        shipped_plist = shipped_by_lot.get(lot_code, [])
        shipped_cases = sum(p.case_count for p in shipped_plist)
        shipped_dates = [p.shipped_at for p in shipped_plist if p.shipped_at]
        out.append({"lot_code": lot_code, "product": plist[0].product,
                    "product_name": product_name_by.get(plist[0].product),
                    "pallet_count": len(plist), "pallet_count_all_time": len(plist) + len(shipped_plist),
                    "total_cases": total_cases,
                    "total_cases_all_time": total_cases + shipped_cases, "by_status": by_status,
                    "first_stocked_at": min(stocked_dates).isoformat() if stocked_dates else None,
                    "last_shipped_at": max(shipped_dates).isoformat() if shipped_dates else None})
    return sorted(out, key=lambda x: x["lot_code"])


def build_pallet(db: Session, payload: dict, user: User) -> Pallet:
    require_perm(user, "warehouse.receive")
    pallet = _build_pallet(db, payload, user, source="manual")
    db.commit()
    db.refresh(pallet)
    return pallet


# SQL Server giới hạn 2100 THAM SỐ BIND/câu lệnh (xem _IN_CHUNK ở trên) — wms_case có 7 cột/
# dòng, 290 dòng/lệnh chừa dư margin cho dưới giới hạn đó.
_CASE_INSERT_CHUNK = 290


def _build_pallet(db: Session, payload: dict, user: User, source: str = "manual",
                   record_build_audit: bool = True) -> Pallet:
    """Lõi tạo pallet, KHÔNG check quyền — dùng chung cho build_pallet() (thao tác tay, tự
    check warehouse.receive) và release_pack_lot_to_wms() (services/batch_pipeline.py, đã tự
    check production.release_to_wms — không bắt người duyệt nhập kho từ Mẻ sản xuất phải có
    thêm quyền warehouse.receive).

    `source` chỉ để đánh dấu hiển thị/kiểm toán — "manual" (thủ kho tự đóng pallot, KHÔNG qua
    duyệt KCS/Giám đốc SX, không link genealogy về lô chiết) hay "production" (đã qua đủ 2 bước
    duyệt qua release_pack_lot_to_wms). KHÔNG dùng để chặn quyền — người dùng đã xác nhận giữ
    nguyên khả năng đóng pallet thủ công (audit rủi ro 2026-09-15), chỉ cần phân biệt rõ khi
    xem danh sách/kiểm toán.

    CHỈ flush() — KHÔNG commit() ở đây (rà soát 2026-12, lỗi #13 "ultrareview"): release_pack_
    lot_to_wms() gọi hàm này NHIỀU LẦN trong 1 vòng lặp (tối đa 500 pallet/lần, xem giới hạn an
    toàn ở đó) để tạo nhiều pallet cho 1 lần duyệt — commit() RIÊNG từng pallet khiến pallet #1..
    k-1 đã ghi CỨNG xuống CSDL trước khi pallet #k lỡ trùng mã (xem stamp/new_id bên dưới) raise
    IntegrityError giữa chừng, để lại các pallet ĐÃ tạo xong KẸT ở status="building" (không bao
    giờ được gán location/chuyển "stored", không link genealogy — vì đoạn code đó nằm NGOÀI hàm
    này, chạy SAU mỗi lần gọi) — vừa là pallet mồ côi vĩnh viễn, vừa khiến tồn kho thành phẩm
    (đếm theo case_count của pallet tồn tại trong bảng, bất kể status) tăng ảo. Người gọi (cả
    build_pallet() lẫn release_pack_lot_to_wms(), hàm sau ĐÃ SẴN 1 db.commit() cuối vòng lặp) tự
    commit() đúng 1 lần — cả mẻ pallet thành công hết hoặc rollback sạch hết (all-or-nothing),
    không còn pallet dở dang nếu va trùng mã giữa chừng.

    stamp: new_id()[:8] (32 bit ngẫu nhiên, thay vì 4 ký tự hex = 16 bit cũ — 65.536 giá trị/
    ngày khiến xác suất trùng ở quy mô ~150-500 pallet/ngày lên tới 16-85%, theo nghịch lý ngày
    sinh nhật) — không loại bỏ hoàn toàn khả năng trùng (vẫn còn `unique=True` ở DB chặn đúng),
    chỉ giảm xuống mức không đáng kể (~0,003% ở 500 pallet/ngày) để all-or-nothing ở trên hiếm
    khi thật sự phải kích hoạt.

    HIỆU NĂNG (sự cố production 2026-12-06/12, release 5.400 thùng/54 pallet mất 24-79 giây,
    giữ giao dịch quá lâu -> khoá bận -> deadlock chéo ở audit.py): wms_case được chèn THEO LÔ
    bằng `db.execute(insert(Case), [...])` (executemany 1 lệnh/mẻ ≤ _CASE_INSERT_CHUNK dòng)
    thay vì 1 `db.add()` + 1 round-trip cho MỖI thùng — mỗi pallet trước đây là N lệnh INSERT
    riêng (N = số thùng/pallet), nay chỉ còn ceil(N/_CASE_INSERT_CHUNK) lệnh.

    `record_build_audit=False` khi gọi TỪ VÒNG LẶP release (release_pack_lot_allocation) — nơi
    gọi đã tự ghi GỘP 1 dòng audit duy nhất cho CẢ lần release (action="release_pack_allocation",
    kèm đủ pallet_codes), nên bỏ audit riêng cho từng pallet trong luồng đó để giảm số lần lấy
    khoá CSDL tuần tự (_acquire_db_lock, xem audit.py) — mỗi lần ghi audit là 1 lần khoá/UNLOCK
    toàn cục, 54 lần/release là chính nguyên nhân giữ giao dịch lâu. Mặc định vẫn True cho
    build_pallet() (đóng pallet thủ công — đây là audit DUY NHẤT của pallet đó, không được bỏ)."""
    n = int(payload.get("case_count", 0) or 0)
    upc = int(payload.get("units_per_case", 24) or 24)
    if n <= 0:
        raise DomainError("Số case phải > 0.")
    if upc <= 0:
        raise DomainError("Số lượng/case (units_per_case) phải > 0.")
    stamp = f"{utcnow():%y%m%d}-{new_id()[:8].upper()}"
    pallet = Pallet(pallet_id=new_id(), pallet_code=f"PLT-{stamp}",
                    product=payload.get("product"), lot_code=payload.get("lot_code"),
                    case_count=n, units_per_case=upc, status="building", source=source,
                    created_by=user.username, created_at=utcnow())
    db.add(pallet)
    db.flush()
    now = utcnow()
    case_rows = [
        {"case_id": new_id(), "case_code": f"CS-{stamp}-{i:03d}", "pallet_id": pallet.pallet_id,
         "product": payload.get("product"), "units": upc, "lot_code": payload.get("lot_code"),
         "created_at": now}
        for i in range(1, n + 1)
    ]
    for i in range(0, len(case_rows), _CASE_INSERT_CHUNK):
        db.execute(insert(Case), case_rows[i:i + _CASE_INSERT_CHUNK])
    if record_build_audit:
        record_audit(db, entity_type="pallet", entity_id=pallet.pallet_id, action="build", actor=user,
                     after={"pallet_code": pallet.pallet_code, "cases": n, "units": n * upc, "source": source})
    db.flush()
    return pallet


def _capacity_ok(db: Session, loc: WmsLocation, exclude_pallet: str = None) -> bool:
    used = db.execute(select(func.count(Pallet.pallet_id)).where(
        Pallet.location_id == loc.loc_id, Pallet.status == "stored",
        Pallet.pallet_id != (exclude_pallet or ""))).scalar() or 0
    return used < loc.capacity


def putaway(db: Session, pallet_id: str, loc_id: str, user: User) -> dict:
    require_perm(user, "warehouse.issue")
    p = db.get(Pallet, pallet_id)
    if not p:
        raise NotFoundError("Pallet không tồn tại.")
    if p.status == "shipped":
        raise DomainError("Pallet đã xuất — không thể cất.")
    # lock_for_update(): khóa THẬT dòng VỊ TRÍ TRƯỚC khi đếm "đã dùng" cho _capacity_ok() — 2 thủ
    # kho cất 2 pallet khác nhau vào CÙNG 1 vị trí còn đúng 1 chỗ trống gần như đồng thời có thể
    # cùng đọc used < capacity là True trước khi bên kia commit, cả 2 cùng qua được kiểm tra rồi
    # cùng ghi location_id — vị trí vượt sức chứa khai báo (audit rủi ro 2026-10-04, cùng lớp
    # race đã sửa cho lot.quantity ở warehouse.py/batches.py::consume_lot). Giữ khóa xuyên suốt
    # tới commit.
    loc = db.execute(lock_for_update(select(WmsLocation).where(
        WmsLocation.loc_id == loc_id), WmsLocation)).scalar_one_or_none()
    if not loc:
        raise NotFoundError("Vị trí không tồn tại.")
    if not _capacity_ok(db, loc, exclude_pallet=pallet_id):
        raise DomainError(f"Vị trí {loc.code} đã đầy (sức chứa {loc.capacity} pallet).")
    before = {"location": p.location_id, "status": p.status}
    p.location_id = loc.loc_id
    p.status = "stored"
    record_audit(db, entity_type="pallet", entity_id=pallet_id, action="putaway", actor=user,
                 before=before, after={"location": loc.code})
    db.commit()
    return {"pallet_code": p.pallet_code, "location": loc.code, "status": p.status}


def ship(db: Session, pallet_id: str, user: User) -> dict:
    require_perm(user, "warehouse.issue")
    # lock_for_update(): khóa THẬT dòng PALLET TRƯỚC khi đọc/kiểm tra status — bấm nhanh 2 lần
    # nút "Xuất" (double-click/mạng chậm) trên CÙNG pallet gần như đồng thời có thể cùng đọc
    # status="stored" trước khi bên kia kịp ghi "shipped", cả 2 cùng qua được kiểm tra rồi cùng
    # ghi đè shipped_at + tạo 2 bản ghi audit "ship" trùng (audit rủi ro 2026-10-04, cùng lớp
    # race đã sửa ở putaway()/batches.py::consume_lot).
    p = db.execute(lock_for_update(select(Pallet).where(
        Pallet.pallet_id == pallet_id), Pallet)).scalar_one_or_none()
    if not p:
        raise NotFoundError("Pallet không tồn tại.")
    if p.status == "shipped":
        raise DomainError("Pallet này đã được xuất trước đó.")
    if p.status != "stored":
        raise DomainError("Pallet chưa được cất vào vị trí kho — phải Cất kho trước khi Xuất.")
    p.status = "shipped"
    p.location_id = None
    p.shipped_at = utcnow()
    record_audit(db, entity_type="pallet", entity_id=pallet_id, action="ship", actor=user,
                 after={"pallet_code": p.pallet_code})
    db.commit()
    return {"pallet_code": p.pallet_code, "status": "shipped"}


def ship_lot(db: Session, lot_code: str, user: User, pallet_count: int = None) -> dict:
    """Xuất pallet còn lại của 1 Lô TP (lot_code) trong 1 lần, thay vì phải xuất từng pallet lẻ
    (yêu cầu người dùng 2026-09-20 — nhiều pallet cùng lô là bình thường theo chuẩn GS1: SSCC
    riêng từng pallet, Batch/Lot Number chung cả lô). Lặp gọi ship() cho từng pallet — giữ
    nguyên đúng 1 bản ghi audit/pallet như xuất tay từng cái.

    `pallet_count` (tùy chọn) — XUẤT MỘT PHẦN thay vì toàn bộ (yêu cầu người dùng 2026-09-20:
    "chọn xuất 1 phần... 300 pallet thì xuất 1 phần trước, khoảng 100 pallet"). Sắp theo
    `created_at` TĂNG DẦN (pallet nhập kho SỚM NHẤT đứng đầu) rồi lấy đúng `pallet_count` pallet
    đầu tiên — tự động FIFO "nhập trước xuất trước", không cho người dùng tự chọn tay từng cái.
    Bỏ trống (None) = xuất TOÀN BỘ như trước đây."""
    require_perm(user, "warehouse.issue")
    pallets = db.execute(select(Pallet).where(
        Pallet.lot_code == lot_code, Pallet.status != "shipped")
        .order_by(Pallet.created_at.asc())).scalars().all()
    if not pallets:
        raise NotFoundError(f"Không có pallet nào của lô '{lot_code}' để xuất (có thể đã xuất hết).")
    if pallet_count is not None:
        if pallet_count <= 0:
            raise DomainError("Số pallet muốn xuất phải lớn hơn 0.")
        if pallet_count > len(pallets):
            raise DomainError(
                f"Lô '{lot_code}' chỉ còn {len(pallets)} pallet chưa xuất, "
                f"không thể xuất {pallet_count} pallet.")
        pallets = pallets[:pallet_count]
    total_cases = sum(p.case_count for p in pallets)
    results = [ship(db, p.pallet_id, user) for p in pallets]
    return {"lot_code": lot_code, "pallet_count": len(results),
            "pallet_codes": [r["pallet_code"] for r in results], "total_cases": total_cases}


def resolve(db: Session, code: str) -> dict:
    """Phân giải barcode pallet/case (cho kiosk/đầu đọc)."""
    p = db.execute(select(Pallet).where(Pallet.pallet_code == code)).scalar_one_or_none()
    if p:
        loc = db.get(WmsLocation, p.location_id) if p.location_id else None
        return {"type": "pallet", "pallet_code": p.pallet_code, "product": p.product,
                "lot_code": p.lot_code, "case_count": p.case_count, "status": p.status,
                "source": p.source, "location": loc.code if loc else None}
    c = db.execute(select(Case).where(Case.case_code == code)).scalar_one_or_none()
    if c:
        pal = db.get(Pallet, c.pallet_id)
        return {"type": "case", "case_code": c.case_code, "product": c.product,
                "units": c.units, "lot_code": c.lot_code,
                "pallet_code": pal.pallet_code if pal else None}
    return {"type": "unknown", "code": code}
