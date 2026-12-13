"""Ghi audit append-only (tài liệu §10.3). Gọi trong cùng transaction với
thay đổi nghiệp vụ để bản ghi audit và dữ liệu nhất quán."""

import hashlib
import json
import threading
from typing import Optional

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .common import new_id, utcnow
from .errors import ServiceBusyError
from .models.audit import AuditLog
from .security import User

# Tuần tự hoá ghi audit để bảo vệ tính toàn vẹn chuỗi hash (seq + prev_hash).
# - Postgres: pg_advisory_xact_lock (giữ tới hết transaction) — chuẩn cho production.
# - SQL Server: sp_getapplock @LockOwner='Transaction' (tự nhả khi commit/rollback).
# - SQLite/đơn tiến trình: KHÔNG có khoá CSDL tương đương (không hỗ trợ advisory lock/
#   sp_getapplock) -> dùng khoá Python (_AUDIT_LOCK) để serialize giữa các thread của uvicorn.
#
# QUAN TRỌNG (sự cố treo app 2026-12-06 + 2026-12-12, ~10-18 tiếng mỗi lần): TRƯỚC ĐÂY
# _AUDIT_LOCK (threading.Lock, dùng chung toàn process) được giữ luôn trong lúc Postgres/MSSQL
# ĐÃ có khoá CSDL riêng (transaction-scoped) bảo vệ đủ rồi — giữ thêm khoá Python nữa gây
# deadlock CHÉO giữa khoá Python và khoá CSDL: request A giữ sp_getapplock + đang chạy transaction
# dài -> request B hết thời gian chờ sp_getapplock (10s) nhưng TRƯỚC ĐÂY code không kiểm tra giá
# trị trả về (sp_getapplock timeout trả -1, KHÔNG raise) nên B chạy tiếp coi như đã có khoá, rồi
# B giữ _AUDIT_LOCK (Python) để SELECT dòng audit cuối -> SELECT đó bị MSSQL chặn bởi dòng audit
# CHƯA COMMIT của A (prod tắt READ_COMMITTED_SNAPSHOT) -> B kẹt vô hạn trong lúc giữ _AUDIT_LOCK.
# A ghi audit tiếp theo (vẫn cùng transaction, applock reentrant OK) nhưng phải chờ _AUDIT_LOCK
# mà B đang giữ -> A chờ B (khoá Python), B chờ A (khoá CSDL) -> treo vĩnh viễn, CSDL không phát
# hiện được vì một nửa vòng chờ nằm ngoài CSDL. Sửa: (1) PHẢI kiểm tra giá trị trả về của
# sp_getapplock, raise ServiceBusyError nếu âm (timeout/lỗi) thay vì chạy tiếp không có khoá;
# (2) CHỈ giữ _AUDIT_LOCK cho SQLite (dialect duy nhất không có khoá CSDL thay thế) — Postgres/
# MSSQL đã serialize đủ bằng khoá CSDL transaction-scoped, không cần/không được chồng thêm khoá
# Python trong lúc chạy truy vấn, vì 2 khoá độc lập đó mới chính là nguồn gây deadlock chéo.
_AUDIT_LOCK = threading.Lock()
_PG_ADVISORY_KEY = 920145         # hằng tuỳ ý, riêng cho audit chain
_LOCK_RESOURCE = "mes_audit_chain"  # tên resource cho sp_getapplock (MSSQL)
_MSSQL_LOCK_TIMEOUT_MS = 10000


def _acquire_db_lock(db: Session) -> None:
    from .database import engine
    name = engine.dialect.name
    if name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _PG_ADVISORY_KEY})
    elif name == "mssql":
        # Khoá ứng dụng phạm vi transaction trên SQL Server — tuần tự hoá ghi audit an toàn
        # khi nhiều worker/replica cùng ghi. sp_getapplock KHÔNG raise khi hết thời gian chờ —
        # trả về mã lỗi (<0) qua @ReturnValue, nên PHẢI đọc và kiểm tra giá trị này (đã từng bỏ
        # sót, xem ghi chú sự cố ở trên) chứ không được coi executing-without-error là đã có khoá.
        result = db.execute(
            text(
                "DECLARE @r INT; "
                "EXEC @r = sp_getapplock @Resource=:r, @LockMode='Exclusive', "
                "@LockOwner='Transaction', @LockTimeout=:timeout_ms; "
                "SELECT @r"
            ),
            {"r": _LOCK_RESOURCE, "timeout_ms": _MSSQL_LOCK_TIMEOUT_MS},
        )
        code = result.scalar()
        # sp_getapplock trả về: 0 = lấy khoá thành công ngay; 1 = thành công sau khi chờ (khoá
        # khác đã nhả); 2 = thành công nhưng có 1 khoá cùng owner khác bị huỷ để nhường; <0 =
        # THẤT BẠI (-1 timeout, -2 bị huỷ do cancel, -3 deadlock, -999 lỗi tham số) -> không có
        # khoá, không được ghi audit (mất tuần tự seq/prev_hash, có thể ghi đè chuỗi hash).
        if code is None or code < 0:
            raise ServiceBusyError(
                "Hệ thống đang bận ghi nhật ký thao tác (audit), vui lòng thử lại sau vài giây.")


def _ts_str(ts) -> str:
    # Chuẩn hóa về UTC naive để hash ổn định giữa lúc ghi (tz-aware) và lúc đọc (SQLite naive).
    return (ts.replace(tzinfo=None) if ts.tzinfo else ts).isoformat()


def _entry_hash(prev_hash: str, fields: dict) -> str:
    payload = (prev_hash or "") + "|" + json.dumps(fields, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def record_audit(
    db: Session,
    *,
    entity_type: str,
    entity_id: str,
    action: str,
    actor: User,
    before: Optional[dict] = None,
    after: Optional[dict] = None,
    reason: Optional[str] = None,
    correlation_id: Optional[str] = None,
) -> AuditLog:
    def _write_entry() -> AuditLog:
        # Lấy bản ghi cuối theo seq (autoflush khiến bản ghi pending cùng transaction hiện ra).
        last = db.execute(select(AuditLog).order_by(AuditLog.seq.desc()).limit(1)).scalar_one_or_none()
        next_seq = (last.seq + 1) if last else 1
        prev_hash = last.entry_hash if last else ""
        ts = utcnow()
        fields = {"seq": next_seq, "entity_type": entity_type, "entity_id": entity_id,
                  "action": action, "actor": actor.username, "actor_role": actor.role,
                  "reason": reason, "before": before, "after": after,
                  "correlation_id": correlation_id, "ts": _ts_str(ts)}
        entry = AuditLog(
            audit_id=new_id(), seq=next_seq, entity_type=entity_type, entity_id=entity_id,
            action=action, actor=actor.username, actor_role=actor.role, reason=reason,
            before=before, after=after, correlation_id=correlation_id, ts=ts,
            prev_hash=prev_hash or None, entry_hash=_entry_hash(prev_hash, fields),
        )
        db.add(entry)
        db.flush()   # phát INSERT trong khoá → seq trùng (nếu có) lỗi ngay tại đây
        return entry

    # Khoá CSDL phạm vi transaction (Postgres/MSSQL) để các giao dịch ghi audit không chen seq.
    _acquire_db_lock(db)
    from .database import engine
    if engine.dialect.name in ("postgresql", "mssql"):
        # Khoá CSDL ở trên ĐÃ đủ serialize giữa các thread/worker (transaction-scoped, tự nhả
        # khi commit/rollback) — KHÔNG được chồng thêm _AUDIT_LOCK (Python) ở đây, vì đó chính
        # là nguyên nhân deadlock chéo đã gây treo app 2 lần (xem ghi chú ở đầu file).
        return _write_entry()
    with _AUDIT_LOCK:
        return _write_entry()


def verify_chain(db: Session) -> dict:
    """Kiểm tra toàn vẹn chuỗi audit (tamper-evident)."""
    rows = db.execute(select(AuditLog).order_by(AuditLog.seq)).scalars().all()
    prev = ""
    for r in rows:
        fields = {"seq": r.seq, "entity_type": r.entity_type, "entity_id": r.entity_id,
                  "action": r.action, "actor": r.actor, "actor_role": r.actor_role,
                  "reason": r.reason, "before": r.before, "after": r.after,
                  "correlation_id": r.correlation_id, "ts": _ts_str(r.ts)}
        expected = _entry_hash(prev, fields)
        if r.entry_hash != expected or (r.prev_hash or "") != (prev or ""):
            return {"intact": False, "broken_at_seq": r.seq, "count": len(rows)}
        prev = r.entry_hash
    return {"intact": True, "count": len(rows)}
