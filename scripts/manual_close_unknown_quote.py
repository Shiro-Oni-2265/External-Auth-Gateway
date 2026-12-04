"""Explicit operator closure of one unknown quote; no Odoo or Telegram calls."""

import argparse

from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import create_app_engine
from app.models import ActionOperation
from app.quotations.execution import QuoteExecutionJob
from app.quotations.manual_resolution import close_unknown_operation
from app.quotations.tracking import QuotationRecordLink


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user-id', type=int, required=True)
    parser.add_argument('--operation-id', required=True)
    parser.add_argument('--actor', required=True)
    parser.add_argument('--reason', required=True)
    parser.add_argument('--accept-duplicate-risk', action='store_true')
    parser.add_argument('--apply', action='store_true', help='Default is read-only preview.')
    args = parser.parse_args()
    sf = sessionmaker(bind=create_app_engine(Settings().DATABASE_URL))
    with sf() as db:
        op = db.query(ActionOperation).filter_by(user_id=args.user_id, operation_id=args.operation_id).first()
        job = db.get(QuoteExecutionJob, (args.operation_id, args.user_id))
        link = db.get(QuotationRecordLink, (args.user_id, args.operation_id))
        print({'operation_id': args.operation_id, 'action_status': op.status if op else None,
               'job_status': job.status if job else None, 'tracked_order_id': link.order_id if link else None,
               'apply': args.apply})
    if args.apply:
        audit = close_unknown_operation(sf, user_id=args.user_id,
            operation_id=args.operation_id, actor=args.actor, reason=args.reason,
            accept_duplicate_risk=args.accept_duplicate_risk)
        print({'operation_id': args.operation_id, 'decision': audit['decision'], 'at': audit['at']})


if __name__ == '__main__':
    main()
