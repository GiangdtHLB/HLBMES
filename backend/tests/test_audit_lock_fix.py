"""Sửa lỗi treo app production 2026-12-06 + 2026-12-12 (gần 10-18 tiếng/lần) — deadlock chéo
giữa khoá Python (_AUDIT_LOCK) và khoá CSDL (sp_getapplock) trong app/audit.py::record_audit.

Cơ chế (đã được phía deploy/IT tái hiện trên SQL Server test, xem note của IT Assistant
2026-12-12): sp_getapplock hết thời gian chờ KHÔNG raise, chỉ trả về mã âm qua @ReturnValue —
code cũ không đọc giá trị này nên chạy tiếp coi như đã có khoá, rồi giữ thêm _AUDIT_LOCK
(threading.Lock dùng chung cả process) trong lúc chạy SELECT bị MSSQL chặn bởi transaction
khác chưa commit (prod tắt READ_COMMITTED_SNAPSHOT) -> request A chờ _AUDIT_LOCK mà request B
đang giữ, B lại chờ khoá CSDL mà A đang giữ -> treo vĩnh viễn, không request nào phát hiện được
vì một nửa vòng chờ nằm ngoài CSDL.

File test này không có SQL Server thật để tái hiện y hệt kịch bản 2 transaction thật (không có
Docker/MSSQL khả dụng trong môi trường chạy test) — thay vào đó verify đúng 2 bất biến mà bản
vá phải đảm bảo, bằng cách giả lập dialect "mssql" qua monkeypatch:
1. sp_getapplock trả mã âm (timeout/lỗi) -> PHẢI raise ServiceBusyError, KHÔNG được ghi audit
   khi không có khoá thật (test_mssql_applock_failure_raises_service_busy_not_silent).
2. Khi dialect là mssql/postgresql (đã có khoá CSDL transaction-scoped), record_audit KHÔNG
   được chồng thêm _AUDIT_LOCK (Python) nữa — đây chính là nguyên nhân deadlock chéo
   (test_mssql_path_does_not_use_python_lock).
Và xác nhận SQLite (dialect duy nhất KHÔNG có khoá CSDL thay thế) vẫn giữ nguyên lớp bảo vệ
_AUDIT_LOCK như trước, không bị gỡ nhầm (test_sqlite_concurrent_writes_still_serialized)."""

import os
import tempfile
import threading

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ["MES_ADMIN_PASSWORD"] = "AdminTest123"

import pytest

from app.main import app  # noqa: F401 — đảm bảo mọi model đã được import/đăng ký
from app.audit import _AUDIT_LOCK, record_audit, verify_chain
from app.database import SessionLocal, engine, init_db
from app.errors import ServiceBusyError
from app.security import User

init_db()

ACTOR = User(username="repro", role="admin")


class _FakeApplockResult:
    def __init__(self, code):
        self._code = code

    def scalar(self):
        return self._code


def test_mssql_applock_failure_raises_service_busy_not_silent(monkeypatch):
    """Trước đây: sp_getapplock timeout (-1) bị bỏ qua, code chạy tiếp như đã có khoá -> ghi
    audit KHÔNG có khoá bảo vệ, có thể chen seq/phá chuỗi hash khi 2 request cùng ghi. Nay phải
    raise ServiceBusyError (503) ngay, không được ghi gì xuống audit_log."""
    monkeypatch.setattr(engine.dialect, "name", "mssql")
    db = SessionLocal()
    try:
        monkeypatch.setattr(db, "execute", lambda *a, **k: _FakeApplockResult(-1))
        with pytest.raises(ServiceBusyError):
            record_audit(db, entity_type="repro_mssql", entity_id="fail", action="a", actor=ACTOR)
    finally:
        db.close()


def test_mssql_path_does_not_use_python_lock(monkeypatch):
    """Nguyên nhân gốc của deadlock chéo: dialect mssql/postgresql vẫn giữ thêm _AUDIT_LOCK
    (Python) dù đã có khoá CSDL transaction-scoped bảo vệ đủ rồi. Giả lập 1 "request khác" đang
    giữ sẵn _AUDIT_LOCK (mô phỏng đúng tình huống gây treo) — nếu bản vá đúng, record_audit với
    dialect mssql phải chạy xong NGAY, không chờ _AUDIT_LOCK."""
    monkeypatch.setattr(engine.dialect, "name", "mssql")
    db = SessionLocal()
    real_execute = db.execute
    calls = {"n": 0}

    def fake_execute(stmt, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:   # lệnh sp_getapplock giả lập — thành công (code=0)
            return _FakeApplockResult(0)
        return real_execute(stmt, *a, **k)

    monkeypatch.setattr(db, "execute", fake_execute)

    _AUDIT_LOCK.acquire()   # mô phỏng 1 request khác đang kẹt trong _AUDIT_LOCK
    try:
        done = threading.Event()
        error = []

        def run():
            try:
                record_audit(db, entity_type="repro_mssql", entity_id="ok", action="a", actor=ACTOR)
                db.commit()
            except Exception as e:  # pragma: no cover - chỉ để báo lỗi rõ ràng ra ngoài thread
                error.append(e)
            finally:
                done.set()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        finished = done.wait(timeout=3)
        assert finished, ("record_audit bị chặn bởi _AUDIT_LOCK dù dialect là mssql — "
                           "đúng nguyên nhân deadlock chéo gây treo app 2026-12-06/12, chưa được sửa")
        if error:
            raise error[0]
    finally:
        _AUDIT_LOCK.release()
        db.close()


def test_sqlite_concurrent_writes_still_serialized():
    """SQLite không có khoá CSDL tương đương (sp_getapplock/advisory lock) -> _AUDIT_LOCK vẫn
    PHẢI là lớp bảo vệ duy nhất cho sqlite, không được gỡ nhầm khi sửa Việc 1 (chỉ bỏ khoá
    Python cho postgresql/mssql, không đụng tới nhánh sqlite). Ghi audit đồng thời từ nhiều
    thread/session riêng, xác nhận chuỗi seq/hash vẫn liền mạch, không gãy."""
    errors = []

    def run(i):
        local_db = SessionLocal()
        try:
            record_audit(local_db, entity_type="repro_sqlite", entity_id=str(i), action="a", actor=ACTOR)
            local_db.commit()
        except Exception as e:
            errors.append(e)
        finally:
            local_db.close()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive(), "1 thread ghi audit trên SQLite bị treo quá 15s"

    assert not errors, errors

    check_db = SessionLocal()
    try:
        result = verify_chain(check_db)
        assert result["intact"], result
    finally:
        check_db.close()
