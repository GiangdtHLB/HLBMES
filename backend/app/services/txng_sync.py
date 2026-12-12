"""Hàm nghiệp vụ đẩy dữ liệu lên Cổng TXNG Quốc gia, theo 3 dịch vụ cốt lõi cho 1 nhà máy bia
(KHÔNG dùng nhóm "vùng trồng" mục 2.2-2.41 của tài liệu — dành cho nông sản trồng trọt, không
áp dụng cho bia):
  - Lệnh sản xuất      (mục 2.6 tài liệu)  <- Lệnh nấu (BrewOrder)
  - Sự kiện tại đơn vị chế biến, đóng gói (mục 2.52) <- Mẻ sản xuất/Lô chiết/Lô thành phẩm
  - Sự kiện tại kho tổng (mục 2.74)        <- nhập/xuất Kho thành phẩm
Cả 2 loại "sự kiện" cùng gọi 1 endpoint chung `/txng/v5/ChuoiSanXuat` (tài liệu không tách URL
riêng theo công đoạn — phân biệt bằng nội dung payload: `idCongViec`/`idDiaDiemSanXuat` + các
trường đặc thù từng công đoạn, VD `nhapHang`/`nguyenLieuDauVaos` cho kho tổng,
`chuoiSanXuat_ChiTiet_SanXuats` cho chế biến đóng gói).

Mới chỉ PHÁC THẢO (yêu cầu người dùng 2026-12-04) — payload nhận trực tiếp dict do nơi gọi tự
build, CHƯA tự động trích xuất từ BrewOrder/BatchExecution/Kho thành phẩm: tài liệu bản 0.5
không nêu đủ chi tiết để khẳng định đúng hình dạng JSON thật (VD mã GTIN sản phẩm — Product
trong MES hiện chưa có cột gtin; idToChuc/idSanPham/idDiaDiemSanXuat là id nội bộ của Cổng TXNG,
phải tạo/tra cứu trước qua các API danh mục khác chưa có trong phác thảo này). Cần test với
Client Id/Secret + sandbox thật trước khi tự động wire vào các luồng nghiệp vụ hiện có (tạo Lệnh
nấu/hoàn tất đóng gói/nhập kho thành phẩm), tránh đẩy sai dữ liệu lên hệ thống của Nhà nước."""

from sqlalchemy.orm import Session

from ..errors import DomainError
from . import txng_client as client


def _sync(db: Session, *, service: str, path: str, entity_type: str, entity_id: str,
         payload: dict, user=None) -> dict:
    cfg = client.get_config(db)
    if not client.is_configured(cfg):
        raise DomainError(
            "Chưa cấu hình/kích hoạt kết nối Cổng TXNG Quốc gia "
            "(Hệ thống → Tích hợp → Truy xuất nguồn gốc Quốc gia).")
    try:
        data = client.call(cfg, "POST", path, payload)
        # Hầu hết API ở tài liệu trả thẳng `data` là 1 chuỗi id (không phải object) — xem ví dụ
        # response ở mục 2.6/2.52/2.74. Chỉ lưu lại khi đúng là string, tránh lưu nhầm cấu trúc
        # khác (list/dict) vào cột trace_code (Unicode(128)).
        raw = data.get("data")
        trace_code = raw if isinstance(raw, str) else None
        client.log_sync(db, service=service, entity_type=entity_type, entity_id=entity_id,
                        payload=payload, success=True, trace_code=trace_code, response=data, user=user)
        return data
    except Exception as e:
        client.log_sync(db, service=service, entity_type=entity_type, entity_id=entity_id,
                        payload=payload, success=False, error=str(e), user=user)
        raise


def sync_production_order(db: Session, brew_order_id: str, payload: dict, user=None) -> dict:
    """Thêm mới lệnh sản xuất — mục 2.6 tài liệu (URL {{api_url}}/txng/v5/LenhSanXuat).
    `payload` kỳ vọng các trường: ngayBatDau, xacNhan, idToChuc, idSanPham, gtin, ten, soLoMe,
    moTa (xem ví dụ Request Body mục 2.6.3 tài liệu)."""
    return _sync(db, service="lenh_san_xuat", path="/txng/v5/LenhSanXuat",
                entity_type="brew_order", entity_id=brew_order_id, payload=payload, user=user)


def sync_processing_event(db: Session, batch_id: str, payload: dict, user=None) -> dict:
    """Thêm mới sự kiện tại đơn vị chế biến, đóng gói — mục 2.52 tài liệu (nấu/lọc/chiết đóng
    gói của nhà máy bia map vào giai đoạn này). `payload` kỳ vọng idCongViec, idToChucHoSo,
    nguoiThucHien, thoiGianBatDau/KetThuc, idDiaDiemSanXuat, idLenhSanXuat,
    chuoiSanXuat_ChiTiet_SanXuats[] (xem ví dụ Request Body mục 2.52.3 tài liệu)."""
    return _sync(db, service="che_bien_dong_goi", path="/txng/v5/ChuoiSanXuat",
                entity_type="batch_execution", entity_id=batch_id, payload=payload, user=user)


def sync_warehouse_event(db: Session, entity_id: str, payload: dict, user=None) -> dict:
    """Thêm mới sự kiện tại kho tổng — mục 2.74 tài liệu (nhập/xuất Kho thành phẩm). `payload`
    kỳ vọng idCongViec, idToChucHoSo, nguoiThucHien, thoiGianBatDau/KetThuc, idDiaDiemSanXuat,
    idLenhSanXuat, nhapHang{sscc}, nguyenLieuDauVaos[] (xem ví dụ Request Body mục 2.74.3
    tài liệu)."""
    return _sync(db, service="kho_tong", path="/txng/v5/ChuoiSanXuat",
                entity_type="warehouse_event", entity_id=entity_id, payload=payload, user=user)
