"""Lỗi nghiệp vụ -> ánh xạ sang HTTP ở tầng router."""


class DomainError(Exception):
    """Lỗi quy tắc nghiệp vụ (HTTP 409/400)."""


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
