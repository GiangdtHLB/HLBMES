"""Cổng API mở cho phần mềm ngoài (ERP/WMS/BI/AI agent).

- /api/v1/*  : endpoint versioned, xác thực bằng X-API-Key (đọc/ghi theo scope).
- Quản trị key & webhook: do người dùng nội bộ vai trò admin (X-Role: admin).
- /api/v1/events: feed sự kiện (từ audit log) cho tích hợp event-driven (§9.1).
"""

from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit import record_audit
from ..common import Role, new_id, utcnow
from ..database import get_db
from ..errors import NotFoundError
from ..models.audit import AuditLog
from ..models.integration import ApiKey, TxngConfig, TxngSyncLog, Webhook
from ..schemas import (
    ScadaEquipmentIn,
    ScadaFieldMappingIn,
    ScadaStepLabelIn,
    SqlConnectionIn,
    TxngConfigIn,
    TxngSyncIn,
)
from ..security import User, get_current_user, require_api_key, require_role
from ..services import ai_tools
from ..services import integration_connection as sqlconn_svc
from ..services import scada_mapping as scada_mapping_svc
from ..services import txng_client, txng_sync


class ExternalEventIn(BaseModel):
    entity_type: str = "external"
    entity_id: str = "-"
    action: str = "external_event"
    reason: Optional[str] = None
    data: Optional[dict] = None
    correlation_id: Optional[str] = None


class WebhookIn(BaseModel):
    target_url: str
    event_types: str = "*"
    secret: Optional[str] = None


class ApiKeyIn(BaseModel):
    name: str = "external"
    scopes: str = "read"

router = APIRouter(tags=["gateway"])

# ---------- /api/v1: dành cho phần mềm ngoài (X-API-Key) ----------
v1 = APIRouter(prefix="/api/v1")


@v1.get("/ping")
def ping(client=Depends(require_api_key())):
    return {"ok": True, "client": client["name"], "version": "v1"}


@v1.get("/production/batches")
def v1_batches(batch_code: str = None, db: Session = Depends(get_db), client=Depends(require_api_key())):
    return ai_tools.get_batch_status(db, batch_code)


@v1.get("/inventory")
def v1_inventory(db: Session = Depends(get_db), client=Depends(require_api_key())):
    return ai_tools.get_inventory_status(db)


@v1.get("/oee")
def v1_oee(line: str = None, db: Session = Depends(get_db), client=Depends(require_api_key())):
    return ai_tools.get_oee(db, line)


@v1.get("/energy")
def v1_energy(db: Session = Depends(get_db), client=Depends(require_api_key())):
    return ai_tools.get_energy_summary(db)


@v1.get("/quality/alerts")
def v1_quality(db: Session = Depends(get_db), client=Depends(require_api_key())):
    return ai_tools.get_quality_alerts(db)


@v1.get("/traceability")
def v1_trace(code: str, db: Session = Depends(get_db), client=Depends(require_api_key())):
    return ai_tools.trace_lot(db, code)


@v1.get("/events")
def v1_events(since_seq: int = 0, limit: int = 100, db: Session = Depends(get_db),
              client=Depends(require_api_key())):
    """Feed sự kiện nghiệp vụ (immutable) cho consumer; phân trang theo seq (§9.1)."""
    rows = db.execute(
        select(AuditLog).where(AuditLog.seq > since_seq)
        .order_by(AuditLog.seq).limit(min(limit, 500))
    ).scalars().all()
    return {"events": [{"seq": r.seq, "entity_type": r.entity_type, "entity_id": r.entity_id,
                        "action": r.action, "actor": r.actor, "occurred_at": r.ts.isoformat()}
                       for r in rows],
            "next_since_seq": rows[-1].seq if rows else since_seq}


@v1.post("/events")
def v1_ingest_event(payload: ExternalEventIn, db: Session = Depends(get_db),
                    client=Depends(require_api_key(write=True))):
    """Nhận event từ hệ ngoài (vd ERP xác nhận) — ghi vào audit log QUA record_audit
    để giữ nguyên chuỗi hash tamper-evident (trước đây insert thẳng làm hỏng chain)."""
    actor = User(username=f"api:{client['name']}", role="external", permissions=set())
    entry = record_audit(db, entity_type=payload.entity_type, entity_id=payload.entity_id,
                         action=payload.action, actor=actor, reason=payload.reason,
                         after=payload.data, correlation_id=payload.correlation_id)
    db.commit()
    return {"accepted": True, "seq": entry.seq}


router.include_router(v1)


# ---------- Quản trị key & webhook (nội bộ, admin) ----------
admin = APIRouter(prefix="/api/integration")


@admin.get("/keys")
def list_keys(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    keys = db.execute(select(ApiKey).order_by(ApiKey.created_at.desc())).scalars().all()
    # che bớt token (chỉ hiện 8 ký tự cuối)
    return [{"key_id": k.key_id, "name": k.name, "scopes": k.scopes, "active": k.active,
             "token_preview": "…" + k.token[-8:], "call_count": k.call_count,
             "last_used_at": k.last_used_at, "created_at": k.created_at} for k in keys]


@admin.post("/keys", status_code=201)
def create_key(payload: ApiKeyIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    token = "mes_" + new_id().replace("-", "") + new_id().replace("-", "")[:8]
    k = ApiKey(key_id=new_id(), name=payload.name, token=token,
               scopes=payload.scopes, created_by=user.username)
    db.add(k)
    db.commit()
    # token đầy đủ chỉ trả về lúc tạo
    return {"key_id": k.key_id, "name": k.name, "scopes": k.scopes, "token": token,
            "note": "Lưu token này — sẽ không hiển thị lại đầy đủ."}


@admin.post("/keys/{key_id}/revoke")
def revoke_key(key_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    k = db.get(ApiKey, key_id)
    if not k:
        raise NotFoundError("Key không tồn tại.")
    k.active = False
    db.commit()
    return {"key_id": key_id, "active": False}


@admin.get("/webhooks")
def list_webhooks(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return db.execute(select(Webhook).order_by(Webhook.created_at.desc())).scalars().all()


@admin.post("/webhooks", status_code=201)
def create_webhook(payload: WebhookIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    w = Webhook(webhook_id=new_id(), target_url=payload.target_url,
                event_types=payload.event_types, secret=payload.secret)
    db.add(w)
    db.commit()
    db.refresh(w)
    return w


@admin.post("/webhooks/{webhook_id}/disable")
def disable_webhook(webhook_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    w = db.get(Webhook, webhook_id)
    if not w:
        raise NotFoundError("Webhook không tồn tại.")
    w.active = False
    db.commit()
    return {"webhook_id": webhook_id, "active": False}


# ---------- Khai báo kết nối CSDL SQL bên ngoài (nội bộ, admin) ----------
@admin.get("/connections")
def list_sql_connections(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return [sqlconn_svc.to_out(c) for c in sqlconn_svc.list_connections(db)]


@admin.post("/connections", status_code=201)
def create_sql_connection(payload: SqlConnectionIn, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    c = sqlconn_svc.create_connection(db, payload.model_dump(), user)
    return sqlconn_svc.to_out(c)


@admin.put("/connections/{connection_id}")
def update_sql_connection(connection_id: str, payload: SqlConnectionIn, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    c = sqlconn_svc.update_connection(db, connection_id, payload.model_dump())
    return sqlconn_svc.to_out(c)


@admin.delete("/connections/{connection_id}", status_code=204)
def delete_sql_connection(connection_id: str, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    sqlconn_svc.delete_connection(db, connection_id)


@admin.post("/connections/{connection_id}/test")
def test_sql_connection(connection_id: str, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return sqlconn_svc.test_connection(db, connection_id)


@admin.get("/connections/{connection_id}/tables")
def list_sql_tables(connection_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return sqlconn_svc.list_tables(db, connection_id)


@admin.get("/connections/{connection_id}/preview-table")
def preview_sql_table(connection_id: str, table: str, limit: int = 5, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return sqlconn_svc.preview_table(db, connection_id, table, limit)


# ---------- Ánh xạ thiết bị + nhãn bước SCADA (nội bộ, admin) — xem services/scada_mapping.py,
# thay EQUIPMENT_NAMES/STEP_LABELS_BY_EQUIPMENT hardcode cũ trong services/brewhouse_external.py.
# Yêu cầu người dùng 2026-12-05: "khai báo ánh xạ tại tab đó của nhà máy đông mai". ----------
@admin.get("/scada-mapping/equipment")
def list_scada_equipment(site: str = "dm", domain: str = "brewhouse", db: Session = Depends(get_db),
                         user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return scada_mapping_svc.list_equipment(db, site, domain)


@admin.put("/scada-mapping/equipment")
def upsert_scada_equipment(payload: ScadaEquipmentIn, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return scada_mapping_svc.upsert_equipment(
        db, payload.site, payload.domain, payload.equipment_id, payload.name,
        payload.step_group, payload.sort_order, user,
    )


@admin.delete("/scada-mapping/equipment/{equipment_id}", status_code=204)
def delete_scada_equipment(equipment_id: int, site: str = "dm", domain: str = "brewhouse",
                           db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    scada_mapping_svc.delete_equipment(db, site, domain, equipment_id)


@admin.get("/scada-mapping/step-labels")
def list_scada_step_labels(site: str = "dm", domain: str = "brewhouse", db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return scada_mapping_svc.list_step_labels(db, site, domain)


@admin.put("/scada-mapping/step-labels")
def upsert_scada_step_label(payload: ScadaStepLabelIn, db: Session = Depends(get_db),
                            user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return scada_mapping_svc.upsert_step_label(
        db, payload.site, payload.domain, payload.step_group, payload.step_no, payload.label, user,
    )


@admin.delete("/scada-mapping/step-labels", status_code=204)
def delete_scada_step_label(site: str, domain: str, step_group: str, step_no: int,
                            db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    scada_mapping_svc.delete_step_label(db, site, domain, step_group, step_no)


# ---------- Ánh xạ trường chuẩn MES -> bảng/cột nguồn SCADA (màn hình chỉ 1 "thiết bị", vd máy
# chiết 30K Realtime) — xem services/scada_mapping.py::ScadaFieldMapping, thay tên bảng/cột
# hardcode cũ trong services/filling_external.py. Yêu cầu người dùng 2026-12-05. ----------
@admin.get("/scada-mapping/field-mapping")
def list_scada_field_mapping(site: str = "dm", domain: str = "filling_30k", db: Session = Depends(get_db),
                             user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return scada_mapping_svc.list_field_mappings(db, site, domain)


@admin.put("/scada-mapping/field-mapping")
def upsert_scada_field_mapping(payload: ScadaFieldMappingIn, db: Session = Depends(get_db),
                               user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    return scada_mapping_svc.upsert_field_mapping(
        db, payload.site, payload.domain, payload.field_key, payload.label,
        payload.source_table, payload.source_column, user,
    )


@admin.delete("/scada-mapping/field-mapping", status_code=204)
def delete_scada_field_mapping(site: str, domain: str, field_key: str,
                               db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    scada_mapping_svc.delete_field_mapping(db, site, domain, field_key)


# ---------- Cổng TXNG Quốc gia (nội bộ, admin) — xem services/txng_client.py/txng_sync.py ----------
_TXNG_SYNC_FNS = {
    "lenh_san_xuat": txng_sync.sync_production_order,
    "che_bien_dong_goi": txng_sync.sync_processing_event,
    "kho_tong": txng_sync.sync_warehouse_event,
}


@admin.get("/txng/config")
def get_txng_config(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    cfg = txng_client.get_config(db)
    if not cfg:
        cfg = TxngConfig(config_id="default")
        db.add(cfg)
        db.commit()
    # Không bao giờ trả lại client_secret thật, chỉ cờ đã đặt hay chưa (mirror SqlConnection).
    return {"enabled": cfg.enabled, "client_id": cfg.client_id, "client_secret_set": bool(cfg.client_secret),
            "sso_url": cfg.sso_url, "api_base_url": cfg.api_base_url,
            "updated_by": cfg.updated_by, "updated_at": cfg.updated_at}


@admin.put("/txng/config")
def update_txng_config(payload: TxngConfigIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    cfg = txng_client.get_config(db)
    if not cfg:
        cfg = TxngConfig(config_id="default")
        db.add(cfg)
    cfg.enabled = payload.enabled
    cfg.client_id = payload.client_id
    if payload.client_secret is not None:   # None = giữ nguyên secret cũ (mirror SqlConnection.password)
        cfg.client_secret = payload.client_secret
    cfg.sso_url = payload.sso_url
    cfg.api_base_url = payload.api_base_url
    cfg.updated_by = user.username
    cfg.updated_at = utcnow()
    db.commit()
    return {"enabled": cfg.enabled, "client_id": cfg.client_id, "client_secret_set": bool(cfg.client_secret),
            "sso_url": cfg.sso_url, "api_base_url": cfg.api_base_url}


@admin.post("/txng/test-token")
def test_txng_token(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    cfg = txng_client.get_config(db)
    if not txng_client.is_configured(cfg):
        return {"ok": False, "message": "Chưa bật/chưa nhập đủ Client Id + Client Secret."}
    try:
        return txng_client.test_token(cfg)
    except Exception as e:
        return {"ok": False, "message": str(e)}


@admin.get("/txng/sync-log")
def list_txng_sync_log(limit: int = 50, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_role(user, Role.ADMIN)
    rows = db.execute(select(TxngSyncLog).order_by(TxngSyncLog.created_at.desc()).limit(min(limit, 200))).scalars().all()
    return rows


@admin.post("/txng/sync/{service}")
def trigger_txng_sync(service: str, payload: TxngSyncIn, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Gửi thử 1 lần lên Cổng TXNG Quốc gia (để kiểm tra khi đã có Client Id/Secret + sandbox
    thật — payload do người gọi tự soạn, xem docstring từng hàm trong services/txng_sync.py về
    hình dạng JSON kỳ vọng)."""
    require_role(user, Role.ADMIN)
    fn = _TXNG_SYNC_FNS.get(service)
    if not fn:
        raise NotFoundError(f"Không có dịch vụ '{service}' (hợp lệ: {', '.join(_TXNG_SYNC_FNS)}).")
    return fn(db, payload.entity_id, payload.payload, user=user)


router.include_router(admin)
