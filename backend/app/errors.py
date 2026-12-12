"""Lỗi nghiệp vụ -> ánh xạ sang HTTP ở tầng router."""


class DomainError(Exception):
    """Lỗi quy tắc nghiệp vụ (HTTP 409/400)."""


class ServiceBusyError(Exception):
    """Hệ thống đang bận do khoá tạm thời ở tầng CSDL (vd sp_getapplock hết thời gian chờ) —
    KHÔNG phải lỗi dữ liệu/nghiệp vụ, client nên thử lại sau vài giây (HTTP 503). Xem
    audit.py::_acquire_db_lock — sự cố treo app 2026-12-06/12 do code cũ không kiểm tra giá
    trị trả về của sp_getapplock khi hết thời gian chờ (trả -1, không raise exception)."""


class NotFoundError(Exception):
    """Không tìm thấy entity (HTTP 404)."""


class PermissionError_(Exception):
    """Vi phạm quyền/segregation of duties (HTTP 403)."""


class AmbiguousNodeError(Exception):
    """Mã tra cứu (genealogy.find_node) khớp NHIỀU node không liên quan — VD lot_code trùng giữa
    2 lô khác năm/kho, không phải 2 dòng cùng 1 lần tách kho (HTTP 409, kèm `candidates` để
    người gọi/UI cho chọn đúng, thay vì tự đoán đại 1 cái — rủi ro thu hồi nhầm lô, audit
    2026-12, lỗi #4 "ultrareview")."""
    def __init__(self, message: str, candidates: list):
        super().__init__(message)
        self.candidates = candidates
