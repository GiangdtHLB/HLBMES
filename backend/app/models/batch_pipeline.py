"""Pipeline thực thi mới cho "Mẻ sản xuất" (BatchExecution) theo blueprint 4 lớp:
mẻ nấu (BatchExecution, có sẵn) → tank lên men (BatchTank) → lô lọc (BatchFilterLot) →
lô thành phẩm (BatchPackLot). Mirror đúng shape/quy ước của models/brewing.py (FermentRecord/
FilterOrderTank/FilterRecord/BottleRecord) nhưng độc lập hoàn toàn — module Nấu-Lọc-Chiết cũ
(BrewBatch/FermentRecord/FilterRecord/BottleRecord) giữ nguyên, không đụng tới.

Chỉ tiêu chất lượng (StageQcGroup) TÁI SỬ DỤNG đúng stage name cũ ("len_men_chinh"/"loc"/
"thanh_pham") qua scope_type mới ("batch_tank"/"batch_filter_lot"/"batch_pack_lot") — xem
services/qc_catalog.py::stage_qc_status (scope_type tự do, không hardwire theo model)."""

from datetime import datetime
from typing import Optional

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, Unicode, UnicodeText, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..common import QualityStatus, UTCDateTime, new_id, utcnow
from ..database import Base


class BatchTank(Base):
    """Tank lên men mới — gộp N mẻ nấu (BatchExecution) vào 1 tank (mirror FermentRecord).
    on_hand giảm theo DELTA khi rút vào lô lọc (mirror FermentRecord.on_hand_cct)."""
    __tablename__ = "batch_tank"
    __table_args__ = (UniqueConstraint("tank_year", "tank_code", name="uq_batch_tank_year_code"),)

    tank_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    tank_code: Mapped[str] = mapped_column(Unicode(64), index=True)
    tank_year: Mapped[int] = mapped_column(Integer, index=True)
    tank_lm: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True, index=True)  # tank vật lý
    product_id: Mapped[Optional[str]] = mapped_column(ForeignKey("product.product_id"), nullable=True, index=True)
    volume_hl: Mapped[float] = mapped_column(Float, default=0.0)     # tổng nạp ban đầu (= tổng actual_qty các mẻ)
    on_hand: Mapped[float] = mapped_column(Float, default=0.0)       # đang tồn
    # KHÔNG còn dùng để hiển thị — trạng thái thật suy hoàn toàn từ on_hand/volume_hl + có Lệnh
    # lọc tham chiếu chưa (xem services/batch_pipeline.py::_tank_status, yêu cầu người dùng
    # 2026-09-01: len_men/cho_loc/loc_1_phan/da_loc_het). Giữ cột lại cho tương thích, không đọc.
    status: Mapped[str] = mapped_column(Unicode(255), default="len_men")
    note: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    locked_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    locked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    quality_status: Mapped[str] = mapped_column(Unicode(255), default=QualityStatus.RELEASED.value)
    # Chụp lại (snapshot) danh sách chỉ tiêu bắt buộc + ngưỡng (Min/Max) đang cấu hình ở Danh
    # mục TẠI THỜI ĐIỂM gộp mẻ vào tank — dict {"len_men_chinh": [...], "len_men_phu": [...]},
    # mỗi phần tử cùng hình dạng với required_params_for_stage() trả về. NULL = tank tạo TRƯỚC
    # khi có cơ chế này (dữ liệu cũ), stage_qc_status tự tra trực tiếp theo Danh mục HIỆN TẠI
    # như trước (xem qc_catalog.py::_snapshot_required_params). Mục đích: Danh mục sửa ngưỡng
    # SAU này KHÔNG được đổi ngược cách đánh giá của các tank đã lên men từ trước — chỉ tank MỚI
    # tạo sau khi sửa mới áp ngưỡng mới (yêu cầu người dùng 2026-10-13).
    qc_spec_snapshot: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)


class BatchTankLink(Base):
    """N mẻ nấu (BatchExecution) -> 1 BatchTank — mirror FermentBrewLink."""
    __tablename__ = "batch_tank_link"

    link_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    tank_id: Mapped[str] = mapped_column(ForeignKey("batch_tank.tank_id"), index=True)
    batch_id: Mapped[str] = mapped_column(ForeignKey("batch_execution.batch_id"), index=True)


class BatchFilterOrder(Base):
    """Lệnh lọc — khai báo TRƯỚC các nguồn (tank lên men và/hoặc lô lọc lọc lại) + SL kế hoạch
    cho 1 đợt lọc, mirror FilterOrder (module Nấu-Lọc-Chiết cũ, bỏ lớp "Lệnh lọc lớn"
    FilterMasterOrder vì không cần thiết cho pipeline mới). Khi tạo Lô lọc thật
    (BatchFilterLot), người dùng CHỌN 1 lệnh lọc còn dùng được thay vì tự chọn lại nguồn — xem
    services/batch_pipeline.py::draw_from_filter_order (mirror routers/brewing.py::add_filter)."""
    __tablename__ = "batch_filter_order"
    __table_args__ = (UniqueConstraint("order_year", "order_code", name="uq_batch_filter_order_year_code"),)

    order_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    order_code: Mapped[str] = mapped_column(Unicode(64), index=True)
    order_year: Mapped[int] = mapped_column(Integer, index=True)
    blend_mode: Mapped[str] = mapped_column(Unicode(32), default="khong_phoi")   # khong_phoi/phoi
    planned_volume_hl: Mapped[float] = mapped_column(Float, default=0.0)    # = tổng planned_v_dich_hl các nguồn
    volume_tolerance_hl: Mapped[float] = mapped_column(Float, default=0.0)
    beer_type_id: Mapped[Optional[str]] = mapped_column(ForeignKey("beer_type.beer_type_id"), nullable=True, index=True)
    finished_product_id: Mapped[Optional[str]] = mapped_column(ForeignKey("finished_product.finished_product_id"),
                                                                nullable=True, index=True)
    # "Loại sản phẩm" (category tự do — Bia chai/Bia lon/Bia hơi/Bia tươi, mirror
    # FinishedProduct.category, xem models/master.py) — khai TRỰC TIẾP ở Lệnh lọc (khác
    # finished_product_id/SKU chính xác, thường CHƯA biết lúc lọc vì 1 tank BBT có thể chiết ra
    # nhiều SKU khác nhau) — dùng để tra đúng nhóm chỉ tiêu Lọc theo (Loại bia, Loại sản phẩm)
    # thay vì phải biết trước SKU (yêu cầu người dùng 2026-09-30).
    category: Mapped[Optional[str]] = mapped_column(Unicode(64), nullable=True, index=True)
    # True nếu beer_type_id do người dùng CHỌN TAY khác với Loại bia suy được từ chính Dịch bia
    # của (các) tank/lô lọc nguồn (VD lọc phối 2 Dịch bia khác Loại bia, không có đáp án "đúng"
    # duy nhất — người lập phải tự chọn 1 Loại bia làm chuẩn tra chỉ tiêu) — lưu lại để biết đây
    # KHÔNG phải Loại bia gốc thật của dịch, tránh hiểu lầm khi tra cứu/kiểm toán sau này (yêu
    # cầu người dùng 2026-09-30: "lưu lại lịch sử đây không phải là dịch bia gốc").
    beer_type_mismatch: Mapped[bool] = mapped_column(Boolean, default=False)
    kcs_lot_no: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)   # người lập tự đánh số
    note: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    # "Ngày giờ tạo lệnh" — mốc HIỆU LỰC người lập tự chọn (mặc định = created_at nếu không chọn,
    # có thể lùi ngày) — coi như lệnh này "được tạo từ" thời điểm này để tra tồn vật tư dự kiến
    # (xem create_filter_order::_filter_order_stock_snapshot_as_of), KHÁC created_at (luôn là lúc
    # bấm "Tạo lệnh lọc" thật, chỉ để hiển thị, không sửa được) — mirror phân biệt StockMovement.ts
    # (ngày hiệu lực) / created_at (ngày tạo phiếu thật) đã dùng ở nơi khác trong hệ thống (yêu
    # cầu người dùng 2026-09-30). Nullable vì lệnh tạo TRƯỚC khi có field này không có giá trị —
    # xem effective_at đó là None thì tự hiểu = created_at.
    effective_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    locked_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    locked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # "Hoàn thành lệnh lọc" — mốc XÁC NHẬN riêng, TÁCH BIỆT khỏi việc từng Lô lọc (BatchFilterLot)
    # con tự bấm "Hoàn thành lọc" của riêng nó (yêu cầu người dùng 2026-09-23: "khi bấm hoàn
    # thành của lô lọc thì chỉ hoàn thành của mã lô lọc đó thôi, chưa phải là hoàn thành lệnh lọc
    # đó" — trước đây status "hoan_thanh" của lệnh lọc suy tự động qua is_complete/
    # consumed_downstream, không có nút riêng). Đặt tên `completed` (không phải `finished`) để
    # không trùng nghĩa với cột `finished_product_id` (FK) đã có sẵn ở model này.
    completed: Mapped[bool] = mapped_column(Boolean, default=False)
    completed_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)


class BatchFilterOrderSource(Base):
    """1 nguồn KẾ HOẠCH (chưa thực rút dịch) khai báo trong 1 BatchFilterOrder — mirror dòng
    "template" của FilterOrderTank (filter_id IS NULL). Khi tạo BatchFilterLot từ lệnh này, mỗi
    dòng ở đây được NHÂN BẢN thành 1 BatchFilterLotSource thật (mirror add_filter)."""
    __tablename__ = "batch_filter_order_source"

    link_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    order_id: Mapped[str] = mapped_column(ForeignKey("batch_filter_order.order_id"), index=True)
    source_type: Mapped[str] = mapped_column(Unicode(16), default="tank")   # tank | filter_lot (lọc lại)
    source_tank_id: Mapped[Optional[str]] = mapped_column(ForeignKey("batch_tank.tank_id"), nullable=True, index=True)
    source_filter_lot_id: Mapped[Optional[str]] = mapped_column(ForeignKey("batch_filter_lot.filter_lot_id"),
                                                                 nullable=True, index=True)
    reason: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)   # bắt buộc khi lọc lại
    planned_v_dich_hl: Mapped[float] = mapped_column(Float, default=0.0)
    seq: Mapped[int] = mapped_column(Integer, default=1)


class BatchFilterOrderMaterialLine(Base):
    """1 dòng vật tư dự kiến (bột trợ lọc/diatomite...) khai báo NGAY LÚC LẬP Lệnh lọc — mirror
    BrewOrderMaterialLine nhưng ĐƠN GIẢN HƠN: không tách "Kho công ty"/"Kho phân xưởng" ở đây
    (không có bước chọn FIFO lúc lập lệnh — FIFO do vận hành tự chọn khi ghi NGUYÊN LIỆU LỌC
    thật ở Lô lọc, xem add_filter_lot_material). Dùng để CHẶN thiếu tồn lúc lập lệnh + làm gợi
    ý khi ghi nguyên liệu thật."""
    __tablename__ = "batch_filter_order_material_line"
    line_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    order_id: Mapped[str] = mapped_column(ForeignKey("batch_filter_order.order_id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    material_id: Mapped[Optional[str]] = mapped_column(ForeignKey("material.material_id"), nullable=True)
    material_name: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    uom: Mapped[Optional[str]] = mapped_column(Unicode(64), nullable=True)
    qty_planned: Mapped[float] = mapped_column(Float, default=0.0)
    stock_company_snapshot: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    stock_workshop_snapshot: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class BatchFilterLot(Base):
    """Lô lọc mới — rút dịch từ 1..N BatchTank (phối) hoặc lọc lại từ 1..N BatchFilterLot khác
    (mirror FilterRecord). on_hand giảm theo DELTA khi tách vào lô thành phẩm."""
    __tablename__ = "batch_filter_lot"
    __table_args__ = (UniqueConstraint("filter_lot_year", "filter_lot_code", name="uq_batch_filter_lot_year_code"),)

    filter_lot_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    filter_lot_code: Mapped[str] = mapped_column(Unicode(64), index=True)
    filter_lot_year: Mapped[int] = mapped_column(Integer, index=True)
    order_id: Mapped[Optional[str]] = mapped_column(ForeignKey("batch_filter_order.order_id"), nullable=True, index=True)
    to_bbt: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True, index=True)  # tank thành phẩm đích (BBT)
    product_id: Mapped[Optional[str]] = mapped_column(ForeignKey("product.product_id"), nullable=True, index=True)
    beer_type_id: Mapped[Optional[str]] = mapped_column(ForeignKey("beer_type.beer_type_id"), nullable=True, index=True)
    finished_product_id: Mapped[Optional[str]] = mapped_column(ForeignKey("finished_product.finished_product_id"),
                                                                nullable=True, index=True)
    # category/beer_type_mismatch: kế thừa NGUYÊN từ Lệnh lọc nguồn (order.category/
    # order.beer_type_mismatch), xem services/batch_pipeline.py::draw_from_filter_order — mirror
    # beer_type_id/finished_product_id ở trên.
    category: Mapped[Optional[str]] = mapped_column(Unicode(64), nullable=True, index=True)
    beer_type_mismatch: Mapped[bool] = mapped_column(Boolean, default=False)
    # volume_hl = v_dich_hl + nuoc_bai_khi_hl (mirror FilterRecord.v_beer_hl), cộng dồn từ MỌI
    # mẻ lọc (BatchFilterLotBatch, mỗi mẻ có thể rút từ NHIỀU nguồn qua BatchFilterLotBatchDraw)
    # — xem services/batch_pipeline.py::_sync_filter_lot_aggregate.
    v_dich_hl: Mapped[float] = mapped_column(Float, default=0.0)         # V dịch nha rút từ tank lên men
    nuoc_bai_khi_hl: Mapped[float] = mapped_column(Float, default=0.0)   # V nước DAW (bài khí) phối vào
    volume_hl: Mapped[float] = mapped_column(Float, default=0.0)    # tổng dự kiến (tổng nguồn)
    on_hand: Mapped[float] = mapped_column(Float, default=0.0)
    # dang_loc (mới tạo) -> hoan_thanh ("Hoàn thành lọc", mốc XÁC NHẬN riêng của vận hành) —
    # CHỈ 2 mốc (đổi từ dang_loc->cho_chiet->chiet_1_phan->da_chiet_het cũ, bỏ hẳn theo yêu cầu
    # người dùng 2026-09-06: tiến độ chiết không còn phản ánh ở Lô lọc nữa, xem riêng
    # BatchPackLot._pack_lot_status) — luôn set rõ ràng ở services/batch_pipeline.py
    # (draw_from_filter_order/draw_from_tank_into_filter_lot/finish_filtering/
    # _sync_filter_lot_status), default ở đây chỉ là an toàn dự phòng, yêu cầu người dùng
    # 2026-09-01.
    status: Mapped[str] = mapped_column(Unicode(255), default="dang_loc")
    note: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # Duyệt KCS — CỜ RIÊNG, khác quality_status (hold/release, mặc định RELEASED ngay từ lúc
    # tạo) — mirror FilterRecord.qc_approved (module cũ). Dùng cờ này (không phải
    # quality_status) để biết lô lọc đã thực sự được KCS ký duyệt hay chưa.
    qc_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    qc_approved_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    qc_approved_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    locked_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    locked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    quality_status: Mapped[str] = mapped_column(Unicode(255), default=QualityStatus.RELEASED.value)
    # Mirror BatchTank.qc_spec_snapshot — chụp lại chỉ tiêu bắt buộc + ngưỡng TẠI LÚC TẠO lô lọc
    # (stage "loc"), là 1 LIST (chỉ 1 stage, khác BatchTank có 2 stage nên phải dùng dict).
    qc_spec_snapshot: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)


class BatchFilterLotSource(Base):
    """1 nguồn (tank hoặc lô lọc khác — lọc lại) tham gia 1 BatchFilterLot — mirror
    FilterOrderTank (dòng "template", filter_id NULL trong module cũ): chỉ khai báo NGUỒN nào,
    khối lượng thực tế rút theo TỪNG MẺ LỌC (BatchFilterLotBatch) qua BatchFilterLotBatchDraw —
    1 mẻ lọc có thể rút CÙNG LÚC từ NHIỀU nguồn (VD phối tank 01 + tank 02 trong 1 lần chạy máy)."""
    __tablename__ = "batch_filter_lot_source"

    link_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    filter_lot_id: Mapped[str] = mapped_column(ForeignKey("batch_filter_lot.filter_lot_id"), index=True)
    source_type: Mapped[str] = mapped_column(Unicode(16), default="tank")   # tank | filter_lot (lọc lại)
    source_tank_id: Mapped[Optional[str]] = mapped_column(ForeignKey("batch_tank.tank_id"), nullable=True, index=True)
    source_filter_lot_id: Mapped[Optional[str]] = mapped_column(ForeignKey("batch_filter_lot.filter_lot_id"),
                                                                 nullable=True, index=True)
    reason: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)   # bắt buộc khi lọc lại
    seq: Mapped[int] = mapped_column(Integer, default=1)


class BatchFilterLotBatch(Base):
    """1 mẻ lọc (1 lần chạy máy lọc) của 1 BatchFilterLot — 1 mẻ có thể rút dịch từ NHIỀU nguồn
    CÙNG LÚC (VD 1 lần chạy máy phối tank lên men 01 + tank 02), mỗi khoản rút theo từng nguồn
    xem BatchFilterLotBatchDraw. nuoc_bai_khi_hl (nước DAW) phối thêm CHUNG cho cả mẻ — KHÔNG rút
    từ tank nào. is_final_batch ("Mẻ cuối") đánh dấu mẻ vét cuối cùng — dùng để loại khỏi phân
    loại hiệu suất (mẻ vét thường có sản lượng thấp, không phản ánh hiệu suất thật).

    created_at/created_by: mốc tạo bản ghi THẬT, bất biến (audit — "người nhập/ngày giờ nhập",
    yêu cầu người dùng 2026-10-11) — KHÔNG dùng để hiển thị "Bắt đầu" nữa (xem started_at).
    started_at: giờ bắt đầu rút dịch THEO NGHIỆP VỤ, sửa được qua popup "Sửa" (mirror cách
    supply_date tách khỏi created_at ở BatchFilterLotMaterialUsage) — TRƯỚC migration
    d2e4f6a8b1c3 trường này không tồn tại, created_at bị dùng kiêm nhiệm cho cả 2 vai trò.
    updated_by/updated_at: ai/khi nào gọi "Kết thúc"/"Sửa" gần nhất cho mẻ này."""
    __tablename__ = "batch_filter_lot_batch"

    batch_link_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    filter_lot_id: Mapped[str] = mapped_column(ForeignKey("batch_filter_lot.filter_lot_id"), index=True)
    batch_seq_no: Mapped[Optional[str]] = mapped_column(Unicode(64), nullable=True)   # "Mẻ lọc số" — tự gõ, không auto-tăng
    nuoc_bai_khi_hl: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    is_final_batch: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    updated_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)


class BatchFilterLotBatchDraw(Base):
    """1 khoản rút dịch từ 1 NGUỒN (BatchFilterLotSource) trong 1 mẻ lọc (BatchFilterLotBatch) —
    1 mẻ có N khoản rút (mỗi nguồn 1 khoản, tự động tạo sẵn theo mọi nguồn đã khai báo của lô lọc
    lúc mở mẻ mới) khi phối nhiều tank lên men trong cùng 1 lần chạy máy."""
    __tablename__ = "batch_filter_lot_batch_draw"

    draw_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    batch_link_id: Mapped[str] = mapped_column(ForeignKey("batch_filter_lot_batch.batch_link_id"), index=True)
    source_link_id: Mapped[str] = mapped_column(ForeignKey("batch_filter_lot_source.link_id"), index=True)
    dich_nha_hl: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class BatchPackLot(Base):
    """Lô thành phẩm mới — tách từ 1 BatchFilterLot (gọi lặp lại để tách nhiều lô, mirror
    BottleRecord). qty (Số lượng cấp chiết, đơn vị LÍT) trừ vào filter_lot.on_hand (đơn vị hl)
    theo DELTA, quy đổi 1 hl = 100 lít (mirror finish_bottle, xem services/batch_pipeline.py::L_PER_HL)."""
    __tablename__ = "batch_pack_lot"
    # lot_no ("Số lô bia" — số GMP thật in trên bao bì): 2026-09-02 từng thêm UniqueConstraint
    # DB thật (pack_lot_year, lot_no) để chặn cứng trùng số lô bia. Gỡ bỏ lại 2026-10-01 (yêu cầu
    # người dùng: "cho phép nhập 2 lô giống nhau và hỏi bạn có muốn nhập 2 lô giống nhau không")
    # — thực tế vận hành đôi khi CẦN lặp lại đúng 1 số lô bia (VD tiếp tục cùng lô vật lý qua
    # nhiều lần tách), nên chuyển hẳn sang cảnh báo + xác nhận lại ở tầng service
    # (split_filter_lot_to_pack_lot::confirm_duplicate_lot_no) thay vì chặn cứng không có đường
    # vòng. Xem migration drop_batch_pack_lot_lotno_unique.
    __table_args__ = (UniqueConstraint("pack_lot_year", "pack_lot_code", name="uq_batch_pack_lot_year_code"),)

    pack_lot_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    pack_lot_code: Mapped[str] = mapped_column(Unicode(64), index=True)
    pack_lot_year: Mapped[int] = mapped_column(Integer, index=True)
    filter_lot_id: Mapped[str] = mapped_column(ForeignKey("batch_filter_lot.filter_lot_id"), index=True)
    qty: Mapped[float] = mapped_column(Float, default=0.0)   # Số lượng cấp chiết, đơn vị LÍT
    finished_product_id: Mapped[Optional[str]] = mapped_column(ForeignKey("finished_product.finished_product_id"),
                                                                nullable=True, index=True)
    lot_no: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    line: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    # Tank BBT vật lý đã chiết từ đó (mirror BottleRecord.from_bbt) + mốc bắt đầu chiết (mirror
    # BottleRecord.bottle_date) — điền lúc tạo, KHÁC created_at (giờ ghi vào hệ thống).
    from_bbt: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True, index=True)
    pack_date: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    note: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    # SL chiết theo ca (mirror BottleRecord.ca1/ca2/ca3), bổ sung giờ bắt đầu/kết thúc từng ca
    # (module cũ không có mốc giờ, chỉ có SL) — điền sau khi tạo, không bắt buộc lúc tạo.
    # "Người nhập/ngày giờ nhập" RIÊNG cho từng ca (yêu cầu người dùng 2026-09-16: mỗi ca có nút
    # Lưu/Sửa/Xóa riêng) — chỉ đóng dấu lại khi CHÍNH ca đó (qty+start+end) thật sự đổi so với
    # đã lưu, mirror batch_tank_daily_reading.measured_by/measured_at (services/batch_tank_log.py
    # ::upsert_daily_readings) — không đè "người nhập" của ca A khi chỉ ca B được sửa.
    ca1_qty: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ca1_start_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ca1_end_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ca1_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    ca1_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ca2_qty: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ca2_start_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ca2_end_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ca2_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    ca2_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ca3_qty: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ca3_start_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ca3_end_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ca3_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    ca3_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    approved_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    approved_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # Phân bổ quy cách đóng gói pallet — nhân viên chiết khai NGAY trong lúc chiết (quyền
    # batch.execute, mirror ca1/2/3 ở trên), KHÔNG chờ Duyệt KCS/Giám đốc duyệt nhập kho (yêu cầu
    # người dùng 2026-09-20: "hiện ra luôn để nhân viên chiết thực hiện" — đảo lại thiết kế cũ
    # gộp vào bước release_pack_lot_to_wms). list[{"spec_id": str, "quantity": float}] — validate
    # khớp đúng ca_total CHỈ lúc release_pack_lot_to_wms thật sự tạo pallet (services/
    # batch_pipeline.py::save_pack_lot_allocations không chặn tổng, vì SL theo ca có thể chưa
    # khai xong hết lúc lưu).
    pack_allocations: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Đã nhập kho thành phẩm (mirror BottleRecord.stocked) — xem
    # services/batch_pipeline.py::release_pack_lot_to_wms. Tách khỏi `approved` (Duyệt KCS) —
    # 2 luồng HOÀN TOÀN ĐỘC LẬP, làm theo thứ tự bất kỳ (yêu cầu người dùng 2026-09-20, đảo lại
    # quyết định ban đầu là release phải chờ approved).
    stocked: Mapped[bool] = mapped_column(Boolean, default=False)
    stocked_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    stocked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    locked_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    locked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    quality_status: Mapped[str] = mapped_column(Unicode(255), default=QualityStatus.RELEASED.value)
    # "Hoàn thành chiết" — mốc XÁC NHẬN riêng của vận hành (mirror BatchFilterLot.status
    # "dang_loc"->"hoan_thanh" qua finish_filtering) — KHÁC `status` (dang_chiet/chiet_1_phan/
    # chiet_het, suy hoàn toàn tự động từ ca1/2/3 + độ rỗng tank BBT nguồn, xem _pack_lot_status)
    # và KHÁC approved/stocked (2 luồng độc lập khác) — yêu cầu người dùng 2026-09-23: "chiết
    # thiếu ô trạng thái, thiếu nút hoàn thành chiết". Khi finished=True, _pack_lot_status trả về
    # "hoan_thanh" thay vì suy theo ca/tồn tank.
    finished: Mapped[bool] = mapped_column(Boolean, default=False)
    finished_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # Mirror BatchTank.qc_spec_snapshot/BatchFilterLot.qc_spec_snapshot — chụp lại chỉ tiêu bắt
    # buộc + ngưỡng TẠI LÚC TÁCH lô thành phẩm (stage "thanh_pham").
    qc_spec_snapshot: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)

    @property
    def ended_at(self) -> Optional[datetime]:
        """Giờ kết thúc chiết — MAX giờ kết thúc trong số các ca ĐÃ khai cả SL và giờ (ca
        thiếu 1 trong 2 không tính, vì chưa xác nhận ca đó thực sự đã chạy xong)."""
        ends = [end for qty, end in (
            (self.ca1_qty, self.ca1_end_at), (self.ca2_qty, self.ca2_end_at), (self.ca3_qty, self.ca3_end_at),
        ) if qty is not None and end is not None]
        return max(ends) if ends else None

    @property
    def unstocked_remainder(self) -> float:
        """Còn bao nhiêu vỉ/két/keg (theo SL đã khai theo ca) CHƯA được Duyệt nhập kho thành
        phẩm — mỗi dòng phân bổ (pack_allocations) giờ có nút "Duyệt nhập kho TP" RIÊNG (xem
        services/batch_pipeline.py::release_pack_lot_allocation), nên 1 lô có thể có phần đã
        duyệt, phần khác vẫn đang chờ. Dùng để cảnh báo trên UI (yêu cầu người dùng 2026-09-20:
        "Có cảnh báo nếu module chiết còn vỉ hoặc két gì đó chưa được duyệt nhập kho thành
        phẩm"). Chỉ tính phần đã LƯU nhưng CHƯA release là "chưa nhập kho" (chưa có pallet thật).

        `self.stocked` luôn thắng, trả về 0 nếu đã True — dữ liệu lô cũ (tạo trước khi có
        release theo từng dòng, 2026-09-20) có thể đã stocked=True từ luồng release nguyên lô
        cũ mà KHÔNG có cờ `released` trên từng dòng pack_allocations, nếu chỉ tính theo dòng sẽ
        báo sai "còn thiếu" cho lô đã nhập kho xong thật."""
        if self.stocked:
            return 0.0
        ca_total = (self.ca1_qty or 0.0) + (self.ca2_qty or 0.0) + (self.ca3_qty or 0.0)
        if ca_total <= 0:
            return 0.0
        released_total = sum(float(r.get("quantity") or 0) for r in (self.pack_allocations or []) if r.get("released"))
        remainder = round(ca_total - released_total, 4)
        return remainder if remainder > 1e-6 else 0.0


class BatchPackLotMaterialUsage(Base):
    """NVL (VD CO2, hóa chất vệ sinh) dùng thật cho 1 lô thành phẩm (chiết) — mirror
    BottleMaterialUsage (module Nấu-Lọc-Chiết cũ)."""
    __tablename__ = "batch_pack_lot_material_usage"

    usage_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    pack_lot_id: Mapped[str] = mapped_column(ForeignKey("batch_pack_lot.pack_lot_id"), index=True)
    lot_id: Mapped[Optional[str]] = mapped_column(ForeignKey("material_lot.lot_id"), nullable=True, index=True)
    movement_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_movement.movement_id"), nullable=True)
    material_name: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    lot_pm: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    lot_date: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # "Ngày cấp" — LUÔN = BatchPackLot.ended_at tại thời điểm ghi dòng này (server tự gán, không
    # nhận input — yêu cầu người dùng 2026-09-16), lưu lại theo TỪNG dòng để hiển thị nhất quán
    # với Lọc mà không cần join ngược lại lô thành phẩm (pack_date/ended_at của lô có thể đổi
    # sau, dòng lịch sử vẫn giữ đúng mốc đã dùng để trừ tồn LÚC ĐÓ).
    supply_date: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    fifo_ok: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    # Bắt buộc khi fifo_ok=False (chọn lô KHÁC lô FIFO cũ nhất) — mirror DispenseLine.reason,
    # yêu cầu người dùng 2026-09-01.
    reason: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    quantity: Mapped[float] = mapped_column(Float, default=0.0)
    uom: Mapped[str] = mapped_column(Unicode(32), default="kg")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)


class BatchFilterLotMaterialUsage(Base):
    """NVL (VD bột trợ lọc/diatomite) dùng thật cho 1 lô lọc — mirror BatchPackLotMaterialUsage/
    FilterMaterialUsage (module Nấu-Lọc-Chiết cũ), yêu cầu người dùng 2026-09-01."""
    __tablename__ = "batch_filter_lot_material_usage"

    usage_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    filter_lot_id: Mapped[str] = mapped_column(ForeignKey("batch_filter_lot.filter_lot_id"), index=True)
    lot_id: Mapped[Optional[str]] = mapped_column(ForeignKey("material_lot.lot_id"), nullable=True, index=True)
    movement_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_movement.movement_id"), nullable=True)
    material_name: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    lot_pm: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    lot_date: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # "Ngày cấp" — mốc HIỆU LỰC dùng để trừ tồn kho phân xưởng (đẩy thẳng vào StockMovement.ts
    # qua warehouse_svc.issue(issued_at=...), xem services/batch_pipeline.py::
    # add_filter_lot_material) — khai tay lúc thêm nguyên liệu, có thể khai lùi ngày, KHÁC
    # created_at (giờ ghi vào hệ thống, không sửa được). Mặc định = utcnow() nếu không khai
    # (yêu cầu người dùng 2026-09-15: "ngày cấp chính là ngày trừ vào tồn kho... không được lấy
    # ngày tạo làm ngày trừ tồn kho").
    supply_date: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    fifo_ok: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    quantity: Mapped[float] = mapped_column(Float, default=0.0)
    uom: Mapped[str] = mapped_column(Unicode(32), default="kg")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    created_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)


class BatchTankProcessLog(Base):
    """Ghi chép lên men (bảng thông tin đầu, biểu mẫu giấy BM 1.11 (06)) cho BatchTank — mirror
    FermentProcessLog (module Nấu-Lọc-Chiết cũ, xem services/ferment_log.py), 1 dòng/tank."""
    __tablename__ = "batch_tank_process_log"

    log_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    tank_id: Mapped[str] = mapped_column(ForeignKey("batch_tank.tank_id"), unique=True, index=True)
    manual_json: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(UnicodeText, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    updated_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)


class BatchTankDailyReading(Base):
    """1 dòng / 1 ngày theo dõi lên men (bảng dưới cùng biểu mẫu giấy BM 1.11 (06)) — mirror
    FermentDailyReading. Mỗi nhóm trường (đo đạc/KCS/trực ca) tự ghi audit trail (by/at) khi có
    giá trị — xem services/batch_tank_log.py::upsert_daily_readings."""
    __tablename__ = "batch_tank_daily_reading"
    __table_args__ = (UniqueConstraint("tank_id", "day_no", name="uq_batch_tank_daily_reading_day"),)

    reading_id: Mapped[str] = mapped_column(Unicode(64), primary_key=True, default=new_id)
    tank_id: Mapped[str] = mapped_column(ForeignKey("batch_tank.tank_id"), index=True)
    day_no: Mapped[int] = mapped_column(Integer)
    reading_date: Mapped[Optional[str]] = mapped_column(Unicode(32), nullable=True)  # ISO "YYYY-MM-DD"
    nhiet_do_c: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    do_s: Mapped[Optional[float]] = mapped_column(Float, nullable=True)          # °P (Plato)
    mat_do_tb: Mapped[Optional[float]] = mapped_column(Float, nullable=True)      # 10^6/ml
    ap_suat_bar: Mapped[Optional[float]] = mapped_column(Float, nullable=True)    # bar
    ph: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    measured_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    measured_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    kcs: Mapped[Optional[str]] = mapped_column(Unicode(64), nullable=True)  # "dat"|"khong_dat"
    kcs_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    kcs_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    truc_ca: Mapped[Optional[str]] = mapped_column(Unicode(64), nullable=True)
    truc_ca_by: Mapped[Optional[str]] = mapped_column(Unicode(255), nullable=True)
    truc_ca_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
