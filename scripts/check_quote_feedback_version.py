"""Read-only evidence for one saved quotation feedback revision."""
import os

from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import create_app_engine
from app.models import User
from app.odoo.client import OdooClient
from app.quotations.approval import QuotationApproval
from app.quotations.interaction import QuoteApprovalDelivery
from app.quotations.pdf_review import _verified_feedback_note
from app.quotations.service import QuotationService, _m2o
from app.quotations.tracking import QuotationRecordLink
from app.security import decrypt_secret


order_id = int(os.environ.get("QUOTE_ORDER_ID", "0"))
if not order_id:
    raise SystemExit("Set QUOTE_ORDER_ID")
settings = Settings()
sf = sessionmaker(bind=create_app_engine(settings.DATABASE_URL))
with sf() as db:
    link = db.query(QuotationRecordLink).filter_by(order_id=order_id).first()
    if link is None:
        raise SystemExit("No Gateway link")
    sale = db.get(User, link.user_id)
    receipts = db.query(QuoteApprovalDelivery).filter_by(
        order_id=order_id, company_id=link.company_id,
    ).filter(QuoteApprovalDelivery.token.like("qfb_%")).all()
    evidence = []
    for receipt in receipts:
        approver = db.query(User).filter_by(
            tenant=sale.tenant, database=sale.database,
            odoo_uid=receipt.approver_user_id,
        ).first()
        evidence.append((receipt, approver.name if approver else None))
    secret = decrypt_secret(sale.credential.encrypted_secret, settings.ENCRYPTION_KEY)
    client = OdooClient(sale.tenant, sale.database)
    quote = QuotationService(client, sale.odoo_uid, secret)._readback(order_id, link.company_id)
    adapter = QuotationApproval(client, sale.odoo_uid, secret, link.company_id)
    print("order", quote["name"], "state", quote["state"], "header_write", quote["write_date"])
    print("lines", [(item["id"], item["product_uom_qty"], item.get("write_date")) for item in quote["lines"]])
    for receipt, name in evidence:
        note_id = _verified_feedback_note(adapter, receipt, quote, name) if name else None
        note = adapter.call("mail.message", "read", [[note_id]], fields=["id", "create_date"]) if note_id else []
        lines = adapter.call("sale.order.line", "read", [quote["order_line"]],
                             fields=["id", "write_date", "write_uid"])
        after = [item["id"] for item in lines if note and item.get("write_date")
                 and item["write_date"] > note[0]["create_date"]
                 and _m2o(item.get("write_uid")) == sale.odoo_uid]
        print("feedback", receipt.status, "note_id", note_id,
              "note_date", note[0]["create_date"] if note else None,
              "sale_lines_edited_after_note", after)
