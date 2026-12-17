"""Đồ thị phả hệ: thêm cạnh và truy ngược/truy xuôi (tài liệu §7.6).

Node = (type, id). Truy ngược (backward) trả về tất cả nguyên liệu/mẻ đã đi
vào một node; truy xuôi (forward) trả về tất cả lô/mẻ sinh ra từ một node.
Có chống chu trình để tránh vòng lặp vô hạn.

NODE_REGISTRY liệt kê mọi loại node được hỗ trợ: "lot"/"batch" là 2 loại gốc
(lô NVL, mẻ của pipeline "Mẻ sản xuất"/BatchExecution) — "batch_tank"/
"batch_filter_lot"/"batch_pack_lot"/"pallet" là chuỗi công đoạn sản xuất bia
thật (Nấu→Lên men→Lọc→Chiết→Kho TP theo pallet, xem routers/batch_pipeline.py
và services/wms.py nơi add_edge() được gọi tại từng bước)."""

from typing import Optional

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import Session

from datetime import date, timedelta

from ..common import GenealogyRelation, new_id, utcnow
from ..errors import AmbiguousNodeError, DomainError
from ..models.batches import BatchExecution
from ..models.batch_pipeline import BatchFilterLot, BatchPackLot, BatchTank
from ..models.master import FinishedProduct, Material
from ..models.materials import GenealogyEdge, MaterialLot
from ..models.wms import Pallet
from . import qc_catalog

# node_type -> (Model, tên cột khóa chính, tên cột mã hiển thị) — dùng để LABEL 1 node đã biết
# type+id (an toàn, tra theo khóa chính, xem _label) VÀ để tra cứu theo mã ở find_node.
NODE_REGISTRY = {
    "lot": (MaterialLot, "lot_id", "lot_code"),
    "batch": (BatchExecution, "batch_id", "batch_code"),
    "batch_tank": (BatchTank, "tank_id", "tank_code"),
    "batch_filter_lot": (BatchFilterLot, "filter_lot_id", "filter_lot_code"),
    "batch_pack_lot": (BatchPackLot, "pack_lot_id", "pack_lot_code"),
    "pallet": (Pallet, "pallet_id", "pallet_code"),
}

# Thứ tự tra mã DUY NHẤT trong find_node — mọi mã ở NODE_REGISTRY đều unique=True nên tra
# thẳng theo thứ tự khai báo, không cần bí danh riêng.
FIND_NODE_ORDER = list(NODE_REGISTRY)
ALIAS_LOOKUP: list = []


def add_edge(
    db: Session,
    *,
    from_type: str,
    from_id: str,
    to_type: str,
    to_id: str,
    relation: str,
    quantity: Optional[float] = None,
    uom: Optional[str] = None,
    source_event: Optional[str] = None,
) -> GenealogyEdge:
    edge = GenealogyEdge(
        edge_id=new_id(),
        from_type=from_type,
        from_id=from_id,
        to_type=to_type,
        to_id=to_id,
        relation=relation,
        quantity=quantity,
        uom=uom,
        source_event=source_event,
        event_time=utcnow(),
    )
    db.add(edge)
    return edge


def _trim_qc(stage: str, label: str, status: dict) -> dict:
    return {"stage": stage, "label": label, "can_release": status["can_release"],
            "pending": status["pending"], "recorded_count": len(status["recorded"]),
            "required_count": len(status["required"])}


def _qc_summary(db: Session, node_type: str, node_id: str) -> list:
    """Tóm tắt tình trạng khai báo chỉ tiêu chất lượng tại 1 node — để Truy xuất hiện được
    NGAY chỉ tiêu NVL/từng công đoạn thay vì chỉ có mã, người dùng khỏi phải mở riêng từng
    màn hình Kho NVL/Mẻ sản xuất để xem. Rỗng nếu node không có bước khai báo chỉ tiêu nào."""
    if node_type == "lot":
        lot = db.get(MaterialLot, node_id)
        if not lot:
            return []
        st = qc_catalog.lot_qc_status(db, lot)
        return [{"stage": "lot", "label": "NVL", "can_release": st["can_release"],
                 "pending": st["pending"], "recorded_count": len(st["recorded"]),
                 "required_count": len(st["required"])}]
    if node_type == "batch_tank":
        t = db.get(BatchTank, node_id)
        if not t:
            return []
        out = []
        for stage, label in (("len_men_chinh", "Lên men chính"), ("len_men_phu", "Lên men phụ")):
            st = qc_catalog.stage_qc_status(db, stage, "batch_tank",
                                            qc_catalog.batch_tank_scope_id(node_id, stage), t.product_id)
            out.append(_trim_qc(stage, label, st))
        return out
    if node_type == "batch_filter_lot":
        fl = db.get(BatchFilterLot, node_id)
        if not fl:
            return []
        st = qc_catalog.stage_qc_status(db, "loc", "batch_filter_lot", node_id, fl.product_id,
                                        finished_product_id=fl.finished_product_id, beer_type_id=fl.beer_type_id,
                                        category=fl.category)
        return [_trim_qc("loc", "Lọc (Mẻ SX)", st)]
    if node_type == "batch_pack_lot":
        p = db.get(BatchPackLot, node_id)
        if not p:
            return []
        fl = db.get(BatchFilterLot, p.filter_lot_id)
        st = qc_catalog.stage_qc_status(db, "thanh_pham", "batch_pack_lot", node_id,
                                        fl.product_id if fl else None, finished_product_id=p.finished_product_id,
                                        beer_type_id=fl.beer_type_id if fl else None,
                                        category=fl.category if fl else None)
        return [_trim_qc("thanh_pham", "Thành phẩm (Mẻ SX)", st)]
    return []


def _period(db: Session, node_type: str, node_id: str) -> Optional[dict]:
    """Mốc bắt đầu/kết thúc hiển thị trên cây truy xuất (dùng lại started_at/ended_at đã có
    sẵn từ tính năng "Trạng thái lô")."""
    if node_type == "pallet":
        p = db.get(Pallet, node_id)
        return {"start": p.created_at, "end": None} if p else None
    if node_type == "batch":
        b = db.get(BatchExecution, node_id)
        return {"start": b.start_at, "end": b.end_at} if b else None
    if node_type == "batch_tank":
        t = db.get(BatchTank, node_id)
        return {"start": t.created_at, "end": None} if t else None
    if node_type == "batch_filter_lot":
        fl = db.get(BatchFilterLot, node_id)
        return {"start": fl.created_at, "end": fl.ended_at} if fl else None
    if node_type == "batch_pack_lot":
        p = db.get(BatchPackLot, node_id)
        return {"start": p.created_at, "end": None} if p else None
    return None


def _material_label(db: Session, lot: MaterialLot) -> Optional[str]:
    """Tên/mã vật tư của 1 lô NVL — dùng để hiển thị "mã nguyên vật liệu" thay vì chỉ mã lô
    trần trụi ở bảng gộp trong renderTree (frontend/app.js) — không phải mọi MaterialLot đều
    gắn material_id (lô thành phẩm/bán thành phẩm dùng product_id thay), nên có thể rỗng."""
    if not lot.material_id:
        return None
    mat = db.get(Material, lot.material_id)
    return f"{mat.code} — {mat.name}" if mat else None


def _label(db: Session, node_type: str, node_id: str) -> dict:
    """Nhãn người-đọc-được cho một node, kèm tóm tắt chỉ tiêu chất lượng (nếu có)."""
    entry = NODE_REGISTRY.get(node_type)
    if not entry:
        return {"type": node_type, "id": node_id, "code": node_id, "qc": [], "period": None}
    model, _pk_attr, code_attr = entry
    obj = db.get(model, node_id)
    code = getattr(obj, code_attr) if obj else node_id
    out = {"type": node_type, "id": node_id, "code": code, "qc": _qc_summary(db, node_type, node_id),
           "period": _period(db, node_type, node_id)}
    if node_type == "lot" and obj:
        out["material_label"] = _material_label(db, obj)
    return out


def delete_edges_for(db: Session, node_type: str, node_id: str) -> None:
    """Xóa mọi cạnh phả hệ (2 chiều) gắn với 1 node khi node đó bị xóa hẳn khỏi hệ thống —
    gọi từ các endpoint DELETE (xóa mẻ/tank/lô lọc/lô thành phẩm ở routers/batch_pipeline.py).
    Không dọn thì cạnh còn trỏ tới id không còn tồn tại — hiện thành node mã ngẫu nhiên vô
    nghĩa mãi mãi ở Truy xuất (không tra được code thật vì bản ghi gốc đã bị xóa)."""
    db.execute(delete(GenealogyEdge).where(or_(
        and_(GenealogyEdge.from_type == node_type, GenealogyEdge.from_id == node_id),
        and_(GenealogyEdge.to_type == node_type, GenealogyEdge.to_id == node_id),
    )))


def _walk(db: Session, node_type: str, node_id: str, direction: str,
          stop_types: Optional[set] = None) -> dict:
    """direction='backward' đi theo cạnh tới->từ (cái gì tạo ra node này);
    direction='forward' đi theo cạnh từ->tới (node này sinh ra cái gì). stop_types: các loại
    node vẫn hiện trong cây nhưng KHÔNG đi tiếp xuống con của nó."""
    stop_types = stop_types or set()
    # memo: (ntype, nid) -> node đã mở rộng ĐẦY ĐỦ (children/qc/period xong xuôi), DÙNG CHUNG cho
    # toàn bộ lệnh gọi — khác `ancestors` (chỉ theo PATH, để phân biệt chu trình thật với diamond
    # hợp lệ, xem comment dưới). Cây con của 1 node CHỈ phụ thuộc chính node đó + dữ liệu
    # GenealogyEdge hiện có, KHÔNG phụ thuộc đường đi đã tới nó — nên khi gặp lại CÙNG 1 node qua
    # 1 nhánh khác (diamond, không phải tổ tiên trên đường đi hiện tại), mở rộng lại là THỪA. Trả
    # về 1 BẢN SAO ở mỗi lần dùng lại (`dict(memo[key])`) để caller gắn relation/quantity/uom
    # riêng của CẠNH dẫn tới nó (xem vòng lặp children bên dưới) mà không đụng tới bản dùng
    # chung — `children` lồng bên trong KHÔNG bị sửa thêm sau khi đã trả về nên dùng chung an
    # toàn (2026-10-01, audit hiệu năng: hồ sơ EBR 1 lô thành phẩm có mẻ nấu dùng NVL mua số
    # lượng lớn, tách lô cho hàng trăm mẻ khác — mỗi lần cây gặp lại lô NVL đó qua nhánh khác lại
    # mở rộng lại y hệt, 1475 node cho 6 mẻ nấu, mất 27-39 giây).
    memo: dict[tuple, dict] = {}

    def recurse(ntype: str, nid: str, ancestors: frozenset) -> dict:
        key = (ntype, nid)
        if key in ancestors:
            # CHỈ đánh dấu "cycle" thật (node tự lặp lại trên CHÍNH đường đi từ gốc xuống) —
            # KHÔNG dùng 1 set "visited" DÙNG CHUNG toàn bộ cây như trước (2026-09-02, audit
            # module "Mẻ sản xuất": phối/lọc lại tạo ra "diamond" hợp lệ trong DAG — VD 1 lô lọc
            # vừa rút trực tiếp từ tank X vừa "lọc lại" từ 1 lô lọc khác cũng rút từ tank X — gặp
            # lại (batch_tank, X) lần 2 qua nhánh khác KHÔNG phải chu trình, nhưng set dùng chung
            # trước đây gắn nhãn "cycle" sai VÀ bỏ dở việc mở rộng nhánh đó). `ancestors` chỉ gồm
            # tổ tiên TRÊN đường đi hiện tại (truyền xuống dạng frozenset mới mỗi lần đệ quy, tự
            # "quên" khi quay lui sang nhánh khác) — 1 diamond thật giờ được mở rộng ĐẦY ĐỦ ở CẢ
            # 2 nhánh (qua `memo`, không phải quét lại CSDL), chỉ chu trình thật (node là tổ tiên
            # của chính nó) mới bị cắt + gắn nhãn — hành vi cây hiển thị KHÔNG đổi so với trước.
            node = _label(db, ntype, nid)
            node["children"] = []
            node["cycle"] = True
            return node
        if key in memo:
            return dict(memo[key])
        node = _label(db, ntype, nid)
        if ntype in stop_types:
            node["children"] = []
            memo[key] = node
            return dict(node)
        ancestors = ancestors | {key}

        if direction == "backward":
            edges = db.execute(
                select(GenealogyEdge).where(
                    GenealogyEdge.to_type == ntype, GenealogyEdge.to_id == nid
                )
            ).scalars().all()
            nexts = [(e.from_type, e.from_id, e) for e in edges]
        else:
            edges = db.execute(
                select(GenealogyEdge).where(
                    GenealogyEdge.from_type == ntype, GenealogyEdge.from_id == nid
                )
            ).scalars().all()
            nexts = [(e.to_type, e.to_id, e) for e in edges]

        children = []
        for nt, ni, e in nexts:
            child = recurse(nt, ni, ancestors)
            child["relation"] = e.relation
            child["quantity"] = e.quantity
            child["uom"] = e.uom
            children.append(child)
        if direction == "backward" and ntype == "batch":
            _attach_dispense_fifo(db, nid, children)
        node["children"] = children
        memo[key] = node
        return dict(node)

    return recurse(node_type, node_id, frozenset())


def _attach_dispense_fifo(db: Session, batch_id: str, children: list[dict]) -> None:
    """Gắn fifo_ok/reason (từ DispenseLine) vào các node "lot" con của 1 Mẻ nấu trong cây Truy
    ngược — trước đây thông tin này CHỈ hiện ở bảng "NVL dùng cho nấu" riêng trong Hồ sơ điện tử
    (mirror services/ebr.py::_batch_materials_display), trùng lặp với bảng NVL đã có sẵn ở Truy
    ngược (yêu cầu người dùng 2026-09-25: gộp FIFO/Lý do vào Truy ngược, bỏ hẳn bảng dưới). Ghép
    theo lot_id trước (chính xác), rồi lot_code (dữ liệu cũ thiếu lot_id) — 1 lô có thể được cấp
    NHIỀU lần vào CÙNG mẻ (nhiều dòng DispenseLine/nhiều cạnh genealogy cùng lot_id), nên ghép
    theo THỨ TỰ xuất hiện (zip) giữa 2 danh sách thay vì chỉ lấy 1 dòng đại diện."""
    from ..models.materials_ext import Dispense, DispenseLine
    lot_children = [c for c in children if c["type"] == "lot"]
    if not lot_children:
        return
    dispense_ids = db.execute(select(Dispense.dispense_id).where(Dispense.batch_id == batch_id)).scalars().all()
    if not dispense_ids:
        return
    lines = db.execute(select(DispenseLine).where(
        DispenseLine.dispense_id.in_(dispense_ids)).order_by(DispenseLine.created_at)).scalars().all()
    by_lot_id: dict[str, list] = {}
    by_lot_code: dict[str, list] = {}
    for l in lines:
        if l.lot_id:
            by_lot_id.setdefault(l.lot_id, []).append(l)
        elif l.lot_code:
            by_lot_code.setdefault(l.lot_code, []).append(l)
    for c in lot_children:
        bucket = by_lot_id.get(c["id"]) or by_lot_code.get(c["code"])
        if bucket:
            line = bucket.pop(0)
            c["fifo_ok"] = line.fifo_ok
            c["reason"] = line.reason


def trace_backward(db: Session, node_type: str, node_id: str) -> dict:
    """Truy ngược: từ thành phẩm về nguyên liệu gốc."""
    return _walk(db, node_type, node_id, "backward")


def trace_forward(db: Session, node_type: str, node_id: str, stop_types: Optional[set] = None) -> dict:
    """Truy xuôi: từ nguyên liệu/mẻ tới các lô thành phẩm — nền tảng recall."""
    return _walk(db, node_type, node_id, "forward", stop_types)


def recall_affected(db: Session, node_type: str, node_id: str) -> list[dict]:
    """Phẳng hoá cây truy xuôi thành danh sách lô bị ảnh hưởng (recall simulation)."""
    tree = trace_forward(db, node_type, node_id)
    out: list[dict] = []
    seen: set[tuple] = set()

    def collect(n: dict) -> None:
        key = (n["type"], n["id"])
        if key not in seen:
            seen.add(key)
            if key != (node_type, node_id):
                out.append({"type": n["type"], "id": n["id"], "code": n["code"]})
        for c in n.get("children", []):
            collect(c)

    collect(tree)
    return out


def list_pack_lots_by_date(db: Session, date_from_str: str, date_to_str: str) -> list[dict]:
    """Liệt kê Lô thành phẩm (batch_pack_lot) theo khoảng `pack_date` (mốc bắt đầu chiết) —
    phục vụ màn Truy xuất: người dùng chọn 1 ngày (hoặc khoảng ngày) thay vì phải gõ sẵn đúng
    mã lô, xem CÓ BAO NHIÊU lô chiết trong khoảng đó rồi bấm vào 1 lô để Truy ngược/Truy xuôi
    (yêu cầu người dùng 2026-12-15). `date_from_str`/`date_to_str` dạng "yyyy-mm-dd", HIỂU LÀ
    ngày giờ VN — quy đổi qua cùng `_vn_day_start_utc` mà filter_production_report đã dùng
    (tránh lỗi naive/tz-aware khi so với `pack_date` tz-aware đọc từ CSDL), `date_to_str` lấy
    TRỌN ngày đó (mốc loại trừ = đầu ngày VN kế tiếp)."""
    from .dashboard import _vn_day_start_utc
    if not date_from_str or not date_to_str:
        raise DomainError("Cần chọn đủ 'Từ ngày' và 'Đến ngày'.")
    day_from = _vn_day_start_utc(date.fromisoformat(date_from_str))
    day_to = _vn_day_start_utc(date.fromisoformat(date_to_str) + timedelta(days=1))
    rows = db.execute(
        select(BatchPackLot).where(BatchPackLot.pack_date >= day_from, BatchPackLot.pack_date < day_to)
        .order_by(BatchPackLot.pack_date.desc())).scalars().all()
    products = {p.finished_product_id: p for p in db.execute(select(FinishedProduct)).scalars().all()}
    return [{
        "pack_lot_id": p.pack_lot_id, "pack_lot_code": p.pack_lot_code, "pack_date": p.pack_date,
        "qty": p.qty, "line": p.line,
        "finished_product_name": products[p.finished_product_id].name if p.finished_product_id in products else None,
    } for p in rows]


def find_node(db: Session, code: str) -> Optional[tuple]:
    """Tìm node theo mã — thử lần lượt từng loại trong FIND_NODE_ORDER (mã nội bộ, duy nhất
    toàn hệ thống) trước, rồi mới thử ALIAS_LOOKUP (số lô người dùng thật sự cầm trong tay/số
    mẻ, có thể trùng — lấy bản ghi mới nhất) -> (type, id).

    NGOẠI LỆ "lot": từ khi 1 lot_code được phép có NHIỀU dòng MaterialLot (1 dòng/kho, xem
    models/materials.py) — mã lô KHÔNG còn duy nhất toàn hệ thống như các loại node khác. Nếu
    khớp nhiều dòng, ưu tiên dòng GỐC (chưa từng là đích của 1 cạnh split/transfer nào — nơi lô
    THẬT SỰ sinh ra, qua receive()/nhập tồn đầu) thay vì 1 dòng ngẫu nhiên: Truy ngược từ dòng
    gốc luôn đầy đủ (đúng nguồn nhập), Truy xuôi từ dòng gốc cũng đầy đủ (đi qua đúng cạnh split
    để tiếp tục vào mọi dòng con ở kho khác) — không dòng nào khác cho kết quả đầy đủ hơn.

    Lọc split/transfer ở trên dựng đồ thị VÔ HƯỚNG nối các dòng khớp mã bằng cạnh split/transfer
    (không chỉ loại "dòng là đích" như bản cũ) rồi gộp thành phần liên thông (Union-Find) — cùng
    1 lô vật lý CHUYỂN QUA LẠI nhiều kho (A→B rồi B→A) khiến MỌI dòng đều từng là đích của 1 cạnh
    nào đó, bản lọc cũ (chỉ loại "dòng là đích") xóa sạch hết rồi `or matches` khôi phục lại
    NGUYÊN danh sách — vẫn >1 dòng nên raise AmbiguousNodeError SAI cho lô hoàn toàn liên quan,
    không phải trùng mã thật (phát hiện qua audit cuongpx 2026-12-09, đo trên dữ liệu prod: 51/118
    mã lô bị chặn 409 oan, tất cả đều cùng vật tư, chỉ là lô tách/điều chuyển qua lại giữa kho).
    Nếu TOÀN BỘ dòng khớp mã rơi vào CÙNG 1 thành phần liên thông — tức luôn LÀ 1 lô vật lý dù đã
    tách/điều chuyển bao nhiêu lần — chọn dòng tạo SỚM NHẤT (created_at nhỏ nhất) làm gốc, không
    raise. Chỉ khi có >=2 thành phần liên thông TÁCH BIỆT (không có cạnh nào nối chúng) mới thật
    sự là 2+ lô KHÔNG LIÊN QUAN tình cờ trùng mã (VD trùng giữa các năm khác nhau, lot_code chỉ
    unique theo lot_year+location, xem models/materials.py::uq_material_lot_year_code_location) —
    KHÔNG được đoán đại 1 dòng: raise AmbiguousNodeError kèm đủ ứng viên để người gọi (router/UI,
    hoặc Trợ lý AI) tự chọn đúng, vì đây chính xác là tình huống rủi ro nhất (thu hồi/truy xuất
    nhầm lô khác năm, audit 2026-12, lỗi #4 "ultrareview": "matches[0] không có ORDER BY, dừng ở
    loại node đầu tiên khớp")."""
    for node_type in FIND_NODE_ORDER:
        model, pk_attr, code_attr = NODE_REGISTRY[node_type]
        matches = db.execute(select(model).where(getattr(model, code_attr) == code)).scalars().all()
        if len(matches) > 1 and node_type == "lot":
            ids = [getattr(m, pk_attr) for m in matches]
            edges = db.execute(select(GenealogyEdge.from_id, GenealogyEdge.to_id, GenealogyEdge.event_time,
                                      GenealogyEdge.edge_id).where(
                GenealogyEdge.from_type == "lot", GenealogyEdge.to_type == "lot",
                GenealogyEdge.relation == GenealogyRelation.SPLIT.value,
                GenealogyEdge.source_event == "transfer",
                GenealogyEdge.from_id.in_(ids), GenealogyEdge.to_id.in_(ids))).all()
            # Khoá so sánh = id CHỮ THƯỜNG: trên prod genealogy_edge.from_id/to_id có dòng lưu
            # CHỮ HOA trong khi material_lot.lot_id chữ thường — SQL Server so sánh không phân
            # biệt hoa/thường nên IN(...) vẫn khớp, nhưng dict Python thì có -> KeyError -> 500
            # (gate MSSQL trên dữ liệu prod 2026-12-13).
            _k = lambda x: str(x).lower()
            parent = {_k(i): _k(i) for i in ids}

            def _find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            for a, b, _t, _e in edges:
                ra, rb = _find(_k(a)), _find(_k(b))
                if ra != rb:
                    parent[ra] = rb
            groups = {}
            for i in ids:
                groups.setdefault(_find(_k(i)), []).append(i)
            if len(groups) == 1:
                # Dòng GỐC = điểm xuất phát của cạnh điều chuyển SỚM NHẤT trong nhóm. KHÔNG dùng
                # min(created_at) một mình: dòng con do _transfer_lot tạo ra CHÉP NGUYÊN created_at
                # của dòng gốc (warehouse.py::_transfer_lot) -> hoà, và min() khi đó phụ thuộc thứ
                # tự trả về của SELECT không ORDER BY — trên SQL Server KHÔNG xác định (gate MSSQL
                # 2026-12-13: test_trace_by_lot_code_bounced_between_warehouses_not_ambiguous chọn
                # nhầm dòng con). Dự phòng (không có cạnh nào có event_time): created_at rồi lot_id.
                timed = [e for e in edges if e[2] is not None]
                origin_id = min(timed, key=lambda e: (e[2], e[3]))[0] if timed else None
                by_id = {_k(getattr(m, pk_attr)): m for m in matches}
                matches = [by_id[_k(origin_id)] if origin_id is not None and _k(origin_id) in by_id else
                           min(matches, key=lambda m: (getattr(m, "created_at"), getattr(m, pk_attr)))]
        if len(matches) > 1:
            raise AmbiguousNodeError(
                f"Mã '{code}' khớp {len(matches)} lô khác nhau (không cùng 1 lần tách kho, thường "
                "do trùng mã giữa các năm) — cần chọn đúng lô trước khi truy xuất/thu hồi.",
                candidates=[{"type": node_type, "id": getattr(m, pk_attr), "code": getattr(m, code_attr),
                            "year": getattr(m, "lot_year", None), "location": getattr(m, "location", None)}
                           for m in matches])
        obj = matches[0] if matches else None
        if obj:
            return (node_type, getattr(obj, pk_attr))
    for node_type, model, pk_attr, code_attr, order_attr in ALIAS_LOOKUP:
        obj = db.execute(
            select(model).where(getattr(model, code_attr) == code)
            .order_by(getattr(model, order_attr).desc())
        ).scalars().first()
        if obj:
            return (node_type, getattr(obj, pk_attr))
    return None
