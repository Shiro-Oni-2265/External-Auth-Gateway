"""Operator-only closure of one uncertain quotation write; never calls Odoo."""

import json
import re
from datetime import UTC, datetime

from app.models import ActionOperation
from app.quotations.execution import QuoteExecutionJob
from app.quotations.tracking import QuotationRecordLink


MANUAL_CLOSED_UNKNOWN = 'manual_closed_unknown'


def close_unknown_operation(sf, *, user_id: int, operation_id: str, actor: str,
                            reason: str, accept_duplicate_risk: bool) -> dict:
    """Record an explicit human decision without claiming that Odoo did not create."""
    if not re.fullmatch(r'op_[a-f0-9]{24}', operation_id):
        raise ValueError('Operation ID không hợp lệ.')
    if not actor.strip() or len(reason.strip()) < 20 or not accept_duplicate_risk:
        raise ValueError('Cần người xử lý, lý do cụ thể và xác nhận rủi ro tạo trùng.')
    with sf() as db:
        operation = db.query(ActionOperation).filter_by(user_id=user_id, operation_id=operation_id).first()
        job = db.get(QuoteExecutionJob, (operation_id, user_id))
        link = db.get(QuotationRecordLink, (user_id, operation_id))
        if not operation or operation.action != 'sales.quotation.create' or not job or not link:
            raise ValueError('Không tìm thấy đủ hồ sơ operation báo giá.')
        if operation.status != 'unknown_result' or job.status != 'unknown_result' or link.order_id:
            raise ValueError('Operation đã đổi trạng thái hoặc đã liên kết Odoo ID; cần đối soát lại.')
        audit = {
            'decision': MANUAL_CLOSED_UNKNOWN,
            'actor': actor.strip(),
            'reason': reason.strip(),
            'at': datetime.now(UTC).isoformat(),
            'previous_status': operation.status,
            'previous_error': operation.error_message,
            'odoo_result': 'unverified',
        }
        changed = db.query(ActionOperation).filter_by(
            user_id=user_id, operation_id=operation_id, status='unknown_result').update({
                'status': MANUAL_CLOSED_UNKNOWN,
                'result_json': json.dumps({'manual_resolution': audit}, ensure_ascii=False),
                'error_message': 'Đã đóng thủ công khi kết quả Odoo chưa xác định; có rủi ro tạo trùng.',
            })
        if changed != 1:
            db.rollback()
            raise ValueError('Operation đã đổi trạng thái trong lúc xử lý.')
        job.status = MANUAL_CLOSED_UNKNOWN
        db.commit()
        return audit
