"""Quality hardcore (tài liệu §7.5): SPC control chart + Western Electric rules,
CAPA workflow, COA (Certificate of Analysis), LIMS-lite sample.

SPC dùng biểu đồ cá thể I-MR: sigma ước lượng = MR-bar / 1.128 (chuẩn công nghiệp),
fallback độ lệch chuẩn mẫu khi không đủ điểm. Cp/Cpk tính theo USL/LSL của QCParameter.
"""

from pathlib import Path
from statistics import mean, pstdev

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit import record_audit
from ..common import Role, execute_in_chunks, new_id, utcnow
from ..config import BASE_DIR
from ..errors import DomainError, NotFoundError
from ..models.batches import BatchExecution
from ..models.quality import Deviation, QualityResult
from ..models.quality_ext import CAPA, CapaAttachment, QCParameter, QCParameterGroupItem, Sample
from ..security import User, require_perm, require_role

CAPA_UPLOAD_DIR = BASE_DIR / "uploads" / "capa"

# Workflow CAPA — 2 bước duyệt tuần tự bắt buộc trước khi đóng: kcs_approval (đã qua
# verification, chờ Trưởng phòng KCS duyệt) -> director_approval (đã qua KCS duyệt, chờ
# Giám đốc/Phó GĐ Sản xuất - Kỹ thuật duyệt) -> closed (đã qua Giám đốc duyệt).
CAPA_TRANSITIONS = {
    "open": {"investigation"},
    "investigation": {"action"},
    "action": {"verification"},
    "verification": {"kcs_approval"},
    "kcs_approval": {"director_approval"},
    "director_approval": {"closed"},
    "closed": set(),
}

_D2 = 1.128  # hệ số d2 cho moving range n=2 (biểu đồ I-MR)


# ============================== SPC ==============================

def _sigma_imr(values: list) -> float:
    """Ước lượng sigma theo I-MR (MR-bar/d2). Fallback stdev tổng thể."""
    if len(values) < 2:
        return 0.0
    mrs = [abs(values[i] - values[i - 1]) for i in range(1, len(values))]
    mr_bar = mean(mrs) if mrs else 0.0
    sigma = mr_bar / _D2 if mr_bar else 0.0
    if sigma <= 0:
        sigma = pstdev(values) if len(values) > 1 else 0.0
    return sigma


def _western_electric(values: list, cl: float, sigma: float) -> list:
    """Trả về list rule vi phạm cho từng điểm (mỗi điểm: list mã rule)."""
    n = len(values)
    flags = [[] for _ in range(n)]
    if sigma <= 0:
        return flags
    s1u, s1l = cl + sigma, cl - sigma
    s2u, s2l = cl + 2 * sigma, cl - 2 * sigma
    s3u, s3l = cl + 3 * sigma, cl - 3 * sigma
    for i, v in enumerate(values):
        # Rule 1: 1 điểm ngoài 3σ
        if v > s3u or v < s3l:
            flags[i].append("R1: ngoài 3σ")
        # Rule 2: 2/3 điểm liên tiếp ngoài 2σ cùng phía
        if i >= 2:
            w = values[i - 2:i + 1]
            if sum(1 for x in w if x > s2u) >= 2:
                flags[i].append("R2: 2/3 ngoài 2σ (trên)")
            if sum(1 for x in w if x < s2l) >= 2:
                flags[i].append("R2: 2/3 ngoài 2σ (dưới)")
        # Rule 3: 4/5 điểm liên tiếp ngoài 1σ cùng phía
        if i >= 4:
            w = values[i - 4:i + 1]
            if sum(1 for x in w if x > s1u) >= 4:
                flags[i].append("R3: 4/5 ngoài 1σ (trên)")
            if sum(1 for x in w if x < s1l) >= 4:
                flags[i].append("R3: 4/5 ngoài 1σ (dưới)")
        # Rule 4: 8 điểm liên tiếp cùng phía mean
        if i >= 7:
            w = values[i - 7:i + 1]
            if all(x > cl for x in w):
                flags[i].append("R4: 8 điểm trên CL")
            if all(x < cl for x in w):
                flags[i].append("R4: 8 điểm dưới CL")
    return flags


def spc_chart(db: Session, parameter: str, scope_type: str = None,
             date_from=None, date_to=None, beer_type_id: str = None) -> dict:
    """Biểu đồ kiểm soát SPC cho một chỉ tiêu (theo tên parameter).

    Lấy chuỗi giá trị QualityResult (status != pending, có value) theo thời gian.
    date_from/date_to (datetime, tùy chọn) lọc theo recorded_at — dùng cho báo cáo QC theo kỳ
    (Nhóm B, port từ phần mềm QLSX cũ) khi người dùng chỉ muốn xem 1 khoảng thời gian thay vì
    toàn bộ lịch sử. beer_type_id (tùy chọn, yêu cầu người dùng 2026-11-05: "xem theo loại bia")
    lọc thêm theo Loại bia — xem qc_catalog.scope_ids_by_beer_type() để biết cách suy từ
    scope_id/scope_type (QualityResult không lưu thẳng beer_type_id); công đoạn NVL ("lot")
    luôn bị loại khi có bộ lọc này vì 1 lô NVL không gán được cho đúng 1 Loại bia.

    Khi có `beer_type_id` VÀ không chọn riêng `scope_type` ("Tất cả công đoạn"), TRƯỚC ĐÂY gộp
    chung TOÀN BỘ scope_id của MỌI công đoạn (batch/batch_tank/work_order/batch_filter_lot/
    batch_pack_lot) vào 1 câu SELECT duy nhất (OR nhiều mệnh đề IN) — Loại bia phổ biến (VD
    Sapphire) cộng dồn đủ 5 loại scope_id có thể vượt trần 2100 tham số bind của SQL Server
    NGAY TRONG 1 CÂU, dù từng mệnh đề IN riêng lẻ còn trong ngưỡng an toàn (bug thực tế phát
    hiện 2026-12-02: màn "QC theo công đoạn" báo lỗi "Internal Server Error" không phải JSON —
    đúng dấu hiệu SQL Server từ chối câu lệnh ở tầng driver, không qua được tới FastAPI để trả
    lỗi JSON tử tế; SQLite dev không bao giờ thấy lỗi này, mirror cảnh báo đã ghi trong docstring
    scope_ids_by_beer_type()). Giờ chạy RIÊNG 1 câu SELECT cho MỖI công đoạn (tự chia mẻ qua
    execute_in_chunks nếu công đoạn đó cũng nhiều), rồi gộp + sắp lại theo recorded_at ở Python —
    không còn câu nào gộp nhiều mệnh đề IN lớn cùng lúc nữa."""
    base_stmt = select(QualityResult).where(
        QualityResult.parameter == parameter, QualityResult.value.isnot(None))
    if date_from:
        base_stmt = base_stmt.where(QualityResult.recorded_at >= date_from)
    if date_to:
        base_stmt = base_stmt.where(QualityResult.recorded_at <= date_to)

    if beer_type_id:
        from . import qc_catalog
        allowed = qc_catalog.scope_ids_by_beer_type(db, beer_type_id)
        scope_id_pairs = [(scope_type, allowed.get(scope_type, set()))] if scope_type else list(allowed.items())
        rows = []
        for st, ids in scope_id_pairs:
            if not ids:
                continue
            rows.extend(execute_in_chunks(
                db, lambda chunk, st=st: base_stmt.where(
                    QualityResult.scope_type == st, QualityResult.scope_id.in_(chunk)),
                list(ids), scalars=True))
        rows.sort(key=lambda r: r.recorded_at or utcnow())
    else:
        stmt = base_stmt.order_by(QualityResult.recorded_at)
        if scope_type:
            stmt = stmt.where(QualityResult.scope_type == scope_type)
        rows = db.execute(stmt).scalars().all()
    values = [r.value for r in rows]
    pts = []
    cl = mean(values) if values else 0.0
    sigma = _sigma_imr(values)
    flags = _western_electric(values, cl, sigma)
    for i, r in enumerate(rows):
        pts.append({"ts": r.recorded_at.isoformat() if r.recorded_at else None,
                    "value": r.value, "by": r.recorded_by, "status": r.status,
                    "violations": flags[i]})
    ucl, lcl = cl + 3 * sigma, cl - 3 * sigma
    # Capability từ QCParameter (nếu định nghĩa) — `name` KHÔNG unique (nhiều stage/nhóm chỉ
    # tiêu dùng chung 1 tên hiển thị, VD "pH"/"Độ màu" xuất hiện ở cả nấu/lọc/thành phẩm), nên
    # .first() (không phải .scalar_one_or_none(), vốn crash MultipleResultsFound khi trùng tên —
    # phát hiện khi build báo cáo "QC theo công đoạn" Nhóm B, 2026-11-05) — chỉ dùng để tham khảo
    # USL/LSL/target/unit hiển thị, không ảnh hưởng tính pass/fail của từng QualityResult (đã có
    # lower_limit/upper_limit riêng từ lúc ghi).
    spec = db.execute(select(QCParameter).where(QCParameter.name == parameter)).scalars().first()
    cp = cpk = usl = lsl = None
    if spec and sigma > 0 and spec.usl is not None and spec.lsl is not None:
        usl, lsl = spec.usl, spec.lsl
        cp = round((usl - lsl) / (6 * sigma), 3)
        cpk = round(min(usl - cl, cl - lsl) / (3 * sigma), 3)
    out_of_control = sum(1 for f in flags if f)
    return {"parameter": parameter, "n": len(values),
            "mean": round(cl, 4), "sigma": round(sigma, 4),
            "ucl": round(ucl, 4), "lcl": round(lcl, 4),
            "usl": usl, "lsl": lsl, "target": spec.target if spec else None,
            "unit": spec.unit if spec else (rows[0].unit if rows else None),
            "cp": cp, "cpk": cpk, "out_of_control": out_of_control,
            "in_control": out_of_control == 0, "points": pts}


def list_qc_parameters(db: Session, active_only: bool = True) -> list:
    stmt = select(QCParameter).order_by(QCParameter.code)
    if active_only:
        stmt = stmt.where(QCParameter.active == True)  # noqa: E712
    rows = db.execute(stmt).scalars().all()
    return [{"param_id": p.param_id, "code": p.code, "name": p.name, "unit": p.unit, "target": p.target,
             "usl": p.usl, "lsl": p.lsl, "stage": p.stage, "method": p.method, "note": p.note,
             "active": p.active, "value_type": p.value_type} for p in rows]


def create_qc_parameter(db: Session, payload: dict, user: User) -> QCParameter:
    require_perm(user, "master.manage")
    if db.execute(select(QCParameter).where(QCParameter.code == payload["code"])).scalar_one_or_none():
        raise DomainError(f"Mã chỉ tiêu '{payload['code']}' đã tồn tại.")
    p = QCParameter(param_id=new_id(), **payload)
    db.add(p)
    record_audit(db, entity_type="qc_parameter", entity_id=p.param_id, action="create",
                 actor=user, after={"code": p.code, "name": p.name})
    db.commit()
    db.refresh(p)
    return p


def update_qc_parameter(db: Session, param_id: str, payload: dict, user: User) -> QCParameter:
    require_perm(user, "master.manage")
    p = db.get(QCParameter, param_id)
    if not p:
        raise NotFoundError("Chỉ tiêu không tồn tại.")
    before = {"code": p.code, "name": p.name, "usl": p.usl, "lsl": p.lsl, "active": p.active}
    for k, v in payload.items():
        setattr(p, k, v)
    record_audit(db, entity_type="qc_parameter", entity_id=p.param_id, action="update",
                 actor=user, before=before, after=payload)
    db.commit()
    db.refresh(p)
    return p


def delete_qc_parameter(db: Session, param_id: str, user: User) -> None:
    """Chỉ xóa được khi chỉ tiêu CHƯA được gán vào bất kỳ Nhóm chỉ tiêu nào
    (QCParameterGroupItem) — tránh xóa "mồ côi" 1 chỉ tiêu đang dùng để cổng nhập kho/duyệt
    công đoạn qua nhóm chứa nó."""
    require_perm(user, "master.manage")
    p = db.get(QCParameter, param_id)
    if not p:
        raise NotFoundError("Chỉ tiêu không tồn tại.")
    used = db.execute(select(QCParameterGroupItem).where(
        QCParameterGroupItem.param_id == param_id)).first()
    if used:
        raise DomainError(f"Không thể xóa — chỉ tiêu '{p.code}' đang được gán vào ít nhất 1 nhóm chỉ tiêu. Hãy gỡ gán trước.")
    record_audit(db, entity_type="qc_parameter", entity_id=param_id, action="delete", actor=user,
                 before={"code": p.code, "name": p.name})
    db.delete(p)
    db.commit()


# ============================== CAPA ==============================

def open_capa(db: Session, payload: dict, user: User) -> CAPA:
    require_perm(user, "quality.deviation")
    if payload.get("deviation_id"):
        if not db.get(Deviation, payload["deviation_id"]):
            raise NotFoundError("Deviation liên kết không tồn tại.")
    capa = CAPA(capa_id=new_id(),
                capa_code=f"CAPA-{utcnow():%Y%m%d}-{new_id()[:5].upper()}",
                deviation_id=payload.get("deviation_id"),
                scope_type=payload.get("scope_type"), scope_id=payload.get("scope_id"),
                title=payload["title"], capa_type=payload.get("capa_type", "corrective"),
                severity=payload.get("severity", "minor"), state="open",
                root_cause=payload.get("root_cause"), action_plan=payload.get("action_plan"),
                owner=payload.get("owner") or user.username, due_date=payload.get("due_date"),
                opened_by=user.username, opened_at=utcnow())
    db.add(capa)
    record_audit(db, entity_type="capa", entity_id=capa.capa_id, action="open", actor=user,
                 after={"code": capa.capa_code, "title": capa.title})
    db.commit()
    db.refresh(capa)
    return capa


def transition_capa(db: Session, capa_id: str, target: str, user: User, payload: dict) -> CAPA:
    capa = db.get(CAPA, capa_id)
    if not capa:
        raise NotFoundError("CAPA không tồn tại.")
    if target not in CAPA_TRANSITIONS.get(capa.state, set()):
        raise DomainError(f"Không thể chuyển CAPA từ {capa.state} sang {target}.")
    payload = payload or {}
    if payload.get("root_cause"):
        capa.root_cause = payload["root_cause"]
    if payload.get("action_plan"):
        capa.action_plan = payload["action_plan"]
    if payload.get("effectiveness"):
        capa.effectiveness = payload["effectiveness"]

    if target == "kcs_approval":
        # Verification xong -> chờ Trưởng phòng KCS duyệt. Do người làm verification thực
        # hiện (không phải KCS), giữ role gate cũ (QA/SUPERVISOR) — bắt buộc đủ hiệu lực.
        require_role(user, Role.QA, Role.SUPERVISOR)
        missing = []
        if not (capa.root_cause and capa.action_plan):
            missing.append("root cause + action plan")
        if not capa.effectiveness:
            missing.append("effectiveness")
        if not payload.get("effectiveness_checked_at"):
            missing.append("ngày kiểm tra hiệu lực")
        if missing:
            raise DomainError("Thiếu trước khi chuyển sang chờ duyệt: " + ", ".join(missing) + ".")
        capa.effectiveness_checked_at = payload["effectiveness_checked_at"]
    elif target == "director_approval":
        # Trưởng phòng KCS duyệt — bắt buộc có nhận xét riêng (không chỉ bấm duyệt suông),
        # cùng mức bắt buộc với close_note ở bước Giám đốc.
        require_perm(user, "quality.capa_approve_kcs")
        if not payload.get("kcs_approval_note"):
            raise DomainError("Thiếu trước khi duyệt: nhận xét của Trưởng phòng KCS.")
        capa.kcs_approval_note = payload["kcs_approval_note"]
        capa.kcs_approved_by = user.username
        capa.kcs_approved_at = utcnow()
    elif target == "closed":
        # Giám đốc/Phó GĐ Sản xuất - Kỹ thuật duyệt (= quyết định đóng CAPA).
        require_perm(user, "quality.capa_approve_director")
        if not payload.get("close_note"):
            raise DomainError("Thiếu trước khi đóng CAPA: ghi chú đóng.")
        if user.username == capa.opened_by and user.role != Role.ADMIN.value:
            raise DomainError("Người đóng phải khác người mở CAPA.")
        capa.close_note = payload["close_note"]
        capa.director_approved_by = user.username
        capa.director_approved_at = utcnow()
        capa.closed_by = user.username
        capa.closed_at = utcnow()

    before = {"state": capa.state}
    capa.state = target
    record_audit(db, entity_type="capa", entity_id=capa.capa_id, action=f"transition:{target}",
                 actor=user, before=before, after={"state": capa.state})
    db.commit()
    db.refresh(capa)
    return capa


def list_capa(db: Session) -> list:
    rows = db.execute(select(CAPA).order_by(CAPA.opened_at.desc())).scalars().all()
    return [{"capa_code": c.capa_code, "title": c.title, "capa_type": c.capa_type,
             "severity": c.severity, "state": c.state, "deviation_id": c.deviation_id,
             "scope_type": c.scope_type, "scope_id": c.scope_id,
             "root_cause": c.root_cause, "action_plan": c.action_plan,
             "effectiveness": c.effectiveness, "effectiveness_checked_at": c.effectiveness_checked_at,
             "close_note": c.close_note, "owner": c.owner, "due_date": c.due_date,
             "opened_by": c.opened_by, "closed_by": c.closed_by,
             "kcs_approved_by": c.kcs_approved_by, "kcs_approved_at": c.kcs_approved_at,
             "kcs_approval_note": c.kcs_approval_note,
             "director_approved_by": c.director_approved_by, "director_approved_at": c.director_approved_at,
             "opened_at": c.opened_at, "closed_at": c.closed_at, "capa_id": c.capa_id} for c in rows]


def add_capa_attachment(db: Session, capa_id: str, file_name: str, content: bytes,
                        note: str, user: User) -> CapaAttachment:
    capa = db.get(CAPA, capa_id)
    if not capa:
        raise NotFoundError("CAPA không tồn tại.")
    attachment_id = new_id()
    dir_path = CAPA_UPLOAD_DIR / capa_id
    dir_path.mkdir(parents=True, exist_ok=True)
    stored_name = f"{attachment_id}_{file_name}"
    (dir_path / stored_name).write_bytes(content)
    att = CapaAttachment(attachment_id=attachment_id, capa_id=capa_id, file_name=file_name,
                         stored_path=str(Path("capa") / capa_id / stored_name),
                         note=note, uploaded_by=user.username, uploaded_at=utcnow())
    db.add(att)
    record_audit(db, entity_type="capa", entity_id=capa_id, action="attach",
                 actor=user, after={"file_name": file_name})
    db.commit()
    db.refresh(att)
    return att


def list_capa_attachments(db: Session, capa_id: str) -> list:
    rows = db.execute(select(CapaAttachment).where(
        CapaAttachment.capa_id == capa_id).order_by(CapaAttachment.uploaded_at.desc())).scalars().all()
    return [{"attachment_id": a.attachment_id, "capa_id": a.capa_id, "file_name": a.file_name,
             "note": a.note, "uploaded_by": a.uploaded_by, "uploaded_at": a.uploaded_at} for a in rows]


def get_capa_attachment(db: Session, attachment_id: str) -> CapaAttachment:
    att = db.get(CapaAttachment, attachment_id)
    if not att:
        raise NotFoundError("Tài liệu đính kèm không tồn tại.")
    return att


def delete_capa_attachment(db: Session, attachment_id: str, user: User) -> None:
    """Chỉ người mở CAPA hoặc admin mới xóa được (mirror quy ước 'chỉ người liên quan/admin
    mới xóa' đã dùng ở nơi khác trong hệ thống)."""
    att = get_capa_attachment(db, attachment_id)
    capa = db.get(CAPA, att.capa_id)
    if capa and user.username != capa.opened_by and user.role != Role.ADMIN.value:
        raise DomainError("Chỉ người mở CAPA hoặc admin mới xóa được tài liệu đính kèm.")
    file_path = BASE_DIR / "uploads" / att.stored_path
    if file_path.exists():
        file_path.unlink()
    record_audit(db, entity_type="capa", entity_id=att.capa_id, action="unattach",
                 actor=user, before={"file_name": att.file_name})
    db.delete(att)
    db.commit()


# ============================== COA ==============================

def coa(db: Session, batch_id: str) -> dict:
    """Certificate of Analysis: tổng hợp QC + spec + verdict cho một mẻ."""
    batch = db.get(BatchExecution, batch_id)
    if not batch:
        raise NotFoundError("Batch không tồn tại.")
    results = db.execute(select(QualityResult).where(
        QualityResult.scope_type == "batch", QualityResult.scope_id == batch_id
    ).order_by(QualityResult.recorded_at)).scalars().all()
    checks = (batch.recipe_snapshot or {}).get("quality_checks", [])
    lines, has_fail, has_pending = [], False, False
    for r in results:
        if r.status == "fail":
            has_fail = True
        elif r.status == "pending":
            has_pending = True
        lines.append({"parameter": r.parameter, "value": r.value, "unit": r.unit,
                      "lower": r.lower_limit, "upper": r.upper_limit, "method": r.method,
                      "verdict": r.status, "by": r.recorded_by,
                      "time": r.recorded_at.isoformat() if r.recorded_at else None})
    # Kiểm tra checkpoint bắt buộc còn thiếu
    tested = {r.parameter for r in results}
    missing = [c.get("parameter") for c in checks if c.get("mandatory") and c.get("parameter") not in tested]
    # Verdict phản ánh ĐÚNG kết quả QC (không bị che bởi trạng thái hành chính của mẻ).
    if has_fail:
        verdict = "FAIL"
    elif missing or has_pending:
        verdict = "PENDING"   # chưa đủ chỉ tiêu / còn chờ kết quả
    elif batch.quality_status == "released":
        verdict = "PASS"
    else:
        verdict = "PENDING"   # các chỉ tiêu đạt nhưng mẻ chưa release
    return {"batch_code": batch.batch_code, "product_id": batch.product_id,
            "planned_qty": batch.planned_qty, "actual_qty": batch.actual_qty, "uom": batch.uom,
            "quality_status": batch.quality_status, "recipe": (batch.recipe_snapshot or {}).get("recipe_id"),
            "version_no": (batch.recipe_snapshot or {}).get("version_no"),
            "results": lines, "missing_mandatory": missing,
            "overall_verdict": verdict, "issued_at": utcnow().isoformat()}


# ============================== LIMS-lite ==============================

def register_sample(db: Session, payload: dict, user: User) -> Sample:
    require_role(user, Role.QA, Role.OPERATOR, Role.SUPERVISOR)
    s = Sample(sample_id=new_id(),
               sample_code=payload.get("sample_code") or f"SMP-{utcnow():%Y%m%d}-{new_id()[:5].upper()}",
               scope_type=payload.get("scope_type", "batch"), scope_id=payload["scope_id"],
               stage=payload.get("stage"), status="registered",
               test_set=payload.get("test_set"), registered_by=user.username,
               registered_at=utcnow(), note=payload.get("note"))
    db.add(s)
    record_audit(db, entity_type="sample", entity_id=s.sample_id, action="register", actor=user,
                 after={"code": s.sample_code, "scope": f"{s.scope_type}:{s.scope_id}"})
    db.commit()
    db.refresh(s)
    return s


def transition_sample(db: Session, sample_id: str, target: str, user: User) -> Sample:
    s = db.get(Sample, sample_id)
    if not s:
        raise NotFoundError("Mẫu không tồn tại.")
    order = {"registered": 0, "in_test": 1, "completed": 2}
    if target not in order or order[target] <= order.get(s.status, -1):
        raise DomainError(f"Không thể chuyển mẫu từ {s.status} sang {target}.")
    s.status = target
    if target == "completed":
        s.completed_at = utcnow()
    record_audit(db, entity_type="sample", entity_id=s.sample_id, action=f"sample:{target}",
                 actor=user, after={"status": target})
    db.commit()
    db.refresh(s)
    return s


def list_samples(db: Session, scope_id: str = None) -> list:
    stmt = select(Sample).order_by(Sample.registered_at.desc())
    if scope_id:
        stmt = stmt.where(Sample.scope_id == scope_id)
    rows = db.execute(stmt).scalars().all()
    # Đếm HÀNG LOẠT số QualityResult/mẫu (1 lần cho CẢ TRANG) thay vì mỗi mẫu tự truy vấn riêng
    # chỉ để lấy len() — audit hiệu năng 2026-12-02, cùng lớp lỗi N+1 đã sửa ở warehouse.py/
    # batch_pipeline.py (hiện chưa có màn hình nào gọi list_samples không scope_id nên N thực tế
    # còn nhỏ, nhưng sửa cho triệt để để không thành bẫy khi tính năng được nối vào giao diện).
    # QualityResult.sample_id lưu THẬT RA là Sample.sample_code (quy ước có sẵn, không phải khoá
    # chính Sample.sample_id) — giữ ĐÚNG tiêu chí so khớp gốc, chỉ gộp thành 1 truy vấn.
    sample_codes = [s.sample_code for s in rows]
    result_count = {}
    for code in execute_in_chunks(db, lambda chunk: select(
            QualityResult.sample_id).where(QualityResult.sample_id.in_(chunk)), sample_codes, scalars=True):
        result_count[code] = result_count.get(code, 0) + 1
    out = []
    for s in rows:
        out.append({"sample_code": s.sample_code, "scope_type": s.scope_type, "scope_id": s.scope_id,
                    "stage": s.stage, "status": s.status, "test_set": s.test_set,
                    "registered_by": s.registered_by, "registered_at": s.registered_at,
                    "completed_at": s.completed_at, "sample_id": s.sample_id,
                    "result_count": result_count.get(s.sample_code, 0)})
    return out
