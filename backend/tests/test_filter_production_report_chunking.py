"""Rà soát 2026-12, lỗi #14 "ultrareview" (CEO đọc được): dashboard.py::filter_production_report
có 6 chỗ `db.execute(select(...).where(X.in_(ids)))` KHÔNG bọc `execute_in_chunks`, trong khi
`days: int = 3650` (mặc định 10 năm) khiến các tập ID (mẻ lọc/lô lọc/tank/sản phẩm/loại bia) tích
luỹ TOÀN BỘ lịch sử — khác hẳn các hàm khác cùng file (`filter_line_utilization_report`) và khác
`warehouse.py` (đã tự bọc execute_in_chunks ở ~12 chỗ từ trước). Rủi ro: SQL Server giới hạn 2.100
tham số bind/câu lệnh, `col.in_([...])` tốn 1 tham số/phần tử — danh sách dài vỡ lỗi "07002 COUNT
field incorrect" (đã gặp thật 2026-10 ở màn Kho TP, xem common.py::IN_CHUNK).

Vá: bọc cả 6 truy vấn bằng `execute_in_chunks` (helper có sẵn, mirror warehouse.py).

SQLite (môi trường test) không có giới hạn 2100 tham số nên không thể tái hiện lỗi 07002 thật
bằng cách revert-rồi-chạy-lại (mirror đúng giải thích trong test_execute_in_chunks.py/
test_dispense_order_rule_chunking.py — 2 file test tiền lệ đã có sẵn cho CÙNG lớp lỗi này). Test
ở đây thay vào đó xác nhận: dựng > IN_CHUNK (900) mẻ lọc rồi gọi filter_production_report, kết quả
phải ĐỦ và ĐÚNG — không rơi/trùng mẻ nào ở ranh giới chia mẻ, đặc biệt mẻ nằm Ở CHUNK CUỐI CÙNG
(sau vị trí IN_CHUNK) vẫn phải xuất hiện đúng filter_lot_code của nó."""

import os
import tempfile
from datetime import timedelta

_TMP = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["MES_DATABASE_URL"] = os.environ.get("MES_TEST_DATABASE_URL") or f"sqlite:///{_TMP.name}"
os.environ["MES_DEV_HEADER_AUTH"] = "0"
os.environ["MES_RL_ENABLED"] = "0"
os.environ.setdefault("MES_LLM_ENABLED", "off")

from app.main import app  # noqa: F401 — import side effect: đăng ký đủ model trước khi dùng ORM khác
from app.common import IN_CHUNK, new_id, utcnow
from app.database import SessionLocal, init_db
from app.models.batch_pipeline import BatchFilterLot, BatchFilterLotBatch
from app.services import dashboard

init_db()


def test_filter_production_report_handles_more_than_in_chunk_filter_lots():
    """> IN_CHUNK (900) mẻ lọc rời rạc (solo, không batch_seq_no) — report phải trả về ĐỦ từng
    ấy dòng, và mẻ cuối cùng (chắc chắn nằm ở chunk thứ 2 của all_batch_ids/filter_lot_ids) phải
    có đúng filter_lot_code của nó — chứng minh không chunk nào bị bỏ sót ở
    batches_by_id/filter_lots_by_id."""
    db = SessionLocal()
    try:
        count = IN_CHUNK + 50   # > 1 chunk, không chia hết IN_CHUNK để lộ lỗi chia dư nếu có
        now = utcnow()
        expected_codes = []
        for i in range(count):
            fl = BatchFilterLot(filter_lot_id=new_id(), filter_lot_code=f"CHUNK14-FL-{i:05d}",
                                filter_lot_year=now.year)
            db.add(fl)
            db.flush()
            b = BatchFilterLotBatch(batch_link_id=new_id(), filter_lot_id=fl.filter_lot_id,
                                    ended_at=now - timedelta(seconds=count - i))
            db.add(b)
            expected_codes.append(fl.filter_lot_code)
        db.commit()

        rows = dashboard.filter_production_report(db, days=1)

        got_codes = {r["filter_lot_code"] for r in rows}
        assert len(rows) == count, f"Thiếu dòng: mong {count}, được {len(rows)}"
        assert got_codes == set(expected_codes), "Rơi/trùng filter_lot_code ở ranh giới chia mẻ"
        # Mẻ cuối cùng (index count-1) nằm chắc chắn ở chunk thứ 2 (sau vị trí IN_CHUNK).
        assert expected_codes[-1] in got_codes
    finally:
        db.close()
