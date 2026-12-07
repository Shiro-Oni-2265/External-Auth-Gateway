"""Read-only Studio approval evidence for one explicitly selected quotation."""
import os

from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import create_app_engine
from app.models import User
from app.odoo.client import OdooClient
from app.quotations.approval import QuotationApproval
from app.quotations.interaction import QuoteApprovalDelivery, QuotePdfMessage
from app.quotations.service import QuotationService
from app.quotations.tracking import QuotationRecordLink
from app.security import decrypt_secret


name = os.environ.get('QUOTE_NAME', '').strip()
if not name:
    raise SystemExit('Set QUOTE_NAME to one quotation number')
settings = Settings()
sf = sessionmaker(bind=create_app_engine(settings.DATABASE_URL))
with sf() as db:
    links = db.query(QuotationRecordLink).filter(
        QuotationRecordLink.order_id.isnot(None)).all()
    for link in links:
        user = db.get(User, link.user_id)
        if not user or not user.credential:
            continue
        secret = decrypt_secret(user.credential.encrypted_secret, settings.ENCRYPTION_KEY)
        client = OdooClient(user.tenant, user.database)
        quote = QuotationService(client, user.odoo_uid, secret)._readback(
            link.order_id, link.company_id)
        if quote.get('name') != name:
            continue
        approval = QuotationApproval(client, user.odoo_uid, secret, link.company_id)
        state = approval.inspect(link.order_id)
        print('quote', {'name': name, 'id': link.order_id, 'company_id': link.company_id,
            'creator_odoo_uid': user.odoo_uid, 'state': quote['state'],
            'write_date': quote.get('write_date'), 'approval_status': state['status']})
        print('rules', [{key: rule.get(key) for key in ('id', 'method', 'active',
            'approver_ids', 'approval_group_id', 'notification_order',
            'exclusive_user', 'can_validate', 'domain')} for rule in state['rules']])
        rule_ids = [rule['id'] for rule in state['rules']]
        for model in ('studio.approval.request', 'studio.approval.entry'):
            available = approval.call(model, 'fields_get', [],
                attributes=['type', 'required', 'readonly', 'relation'])
            columns = [key for key in ('id', 'rule_id', 'res_id', 'user_id',
                'approved', 'create_date', 'write_date') if key in available]
            rows = approval.call(model, 'search_read', [[
                ('res_id', '=', link.order_id), ('rule_id', 'in', rule_ids)]],
                fields=columns) if rule_ids else []
            print(model, rows)
            if model == 'studio.approval.request':
                print('request_create_access', approval.call(model,
                    'check_access_rights', ['create'], raise_exception=False))
                print('request_field_metadata', {key: available[key]
                    for key in available if key in ('rule_id', 'res_id', 'user_id',
                    'res_model', 'res_model_id', 'activity_ids', 'create_uid')})
                examples = approval.call(model, 'search_read', [[
                    ('rule_id', 'in', rule_ids)]], fields=columns, limit=5,
                    order='id desc') if rule_ids else []
                print('other_request_examples', examples)
                for example in examples[:2]:
                    sample_activities = approval.call('mail.activity', 'search_read', [[
                        ('res_model', '=', 'sale.order'),
                        ('res_id', '=', example['res_id'])]], fields=['id',
                        'user_id', 'summary', 'activity_type_id', 'create_date'])
                    print('other_request_activities', example['res_id'], sample_activities)
        activities = approval.call('mail.activity', 'search_read', [[
            ('res_model', '=', 'sale.order'), ('res_id', '=', link.order_id)]],
            fields=['id', 'user_id', 'summary', 'create_date', 'date_deadline'])
        print('activities', activities)
        print('activity_create_access', approval.call('mail.activity',
            'check_access_rights', ['create'], raise_exception=False))
        print('sale_model', approval.call('ir.model', 'search_read', [[
            ('model', '=', 'sale.order')]], fields=['id'], limit=2))
        print('todo_activity_type', approval.call('ir.model.data', 'search_read', [[
            ('module', '=', 'mail'), ('name', '=', 'mail_activity_data_todo'),
            ('model', '=', 'mail.activity.type')]], fields=['res_id'], limit=2))
        messages = approval.call('mail.message', 'search_read', [[
            ('model', '=', 'sale.order'), ('res_id', '=', link.order_id)]],
            fields=['id', 'author_id', 'subtype_id', 'create_date', 'message_type'],
            order='id desc', limit=10)
        print('recent_chatter_metadata', messages)
        pdfs = db.query(QuotePdfMessage).filter_by(tenant=user.tenant,
            database=user.database, order_id=link.order_id).all()
        print('gateway_pdfs', [{'version': pdf.version,
            'message_id': pdf.message_id, 'created_at': pdf.created_at} for pdf in pdfs])
        deliveries = db.query(QuoteApprovalDelivery).filter_by(
            order_id=link.order_id, company_id=link.company_id).all()
        print('gateway_deliveries', [{'rule_id': row.rule_id,
            'approver_user_id': row.approver_user_id, 'status': row.status,
            'message_id': row.message_id, 'created_at': row.created_at}
            for row in deliveries])
        break
    else:
        print('quote_not_found_in_gateway_links', name)
