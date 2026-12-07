"""Read only: summarize approval rules and Telegram linkage without secrets."""
import os

from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import create_app_engine
from app.models import TelegramConnection, User
from app.quotations.interaction import QuoteApprovalDelivery
from app.odoo.client import OdooClient
from app.quotations.approval import QuotationApproval
from app.quotations.service import QuotationService
from app.quotations.tracking import QuotationRecordLink
from app.security import decrypt_secret


settings = Settings()
sf = sessionmaker(bind=create_app_engine(settings.DATABASE_URL))
print('approval_flag=' + str(settings.ENABLE_QUOTATION_APPROVAL_FLOW))
with sf() as db:
    links = db.query(QuotationRecordLink).filter(QuotationRecordLink.order_id.isnot(None)).order_by(
        QuotationRecordLink.created_at.desc()).limit(20).all()
    for link in links:
        user = db.get(User, link.user_id)
        if not user or not user.credential:
            continue
        secret = decrypt_secret(user.credential.encrypted_secret, settings.ENCRYPTION_KEY)
        client = OdooClient(user.tenant, user.database)
        service = QuotationService(client, user.odoo_uid, secret)
        try:
            order = service._readback(link.order_id, link.company_id)
            wanted = os.environ.get('QUOTE_NAME', '').strip()
            if wanted and order.get('name') != wanted:
                continue
            state = QuotationApproval(client, user.odoo_uid, secret, link.company_id).inspect(link.order_id)
            print('record_found=true order_id=' + str(link.order_id) +
                  ' creator_odoo_id=' + str(user.odoo_uid) +
                  ' status=' + state['status'] + ' rule_count=' + str(len(state['rules'])))
            for rule in state['rules']:
                ids = rule.get('approver_ids') or []
                connected = db.query(TelegramConnection).join(User, User.id == TelegramConnection.user_id).filter(
                    User.tenant == user.tenant, User.database == user.database,
                    User.odoo_uid.in_(ids), TelegramConnection.status == 'connected').count() if ids else 0
                print('rule=' + str(rule['id']) + ' approvers=' + str(len(ids)) +
                      ' linked=' + str(connected) + ' order=' + str(rule.get('notification_order')) +
                      ' exclusive=' + str(rule.get('exclusive_user')) +
                      ' requester_can_validate=' + str(rule.get('can_validate')))
                people = QuotationApproval(client, user.odoo_uid, secret, link.company_id).call(
                    'res.users', 'search_read', [[('id', 'in', ids)]],
                    fields=['id', 'name'], limit=len(ids)) if ids else []
                for person in people:
                    match = db.query(User).filter_by(tenant=user.tenant, database=user.database,
                        odoo_uid=person['id'], active=True).first()
                    connection = match.telegram_connection if match else None
                    connected = bool(connection and connection.status == 'connected'
                        and connection.private_chat_id and connection.telegram_user_id)
                    print('approver_odoo_id=' + str(person['id']) + ' name=' + person['name'] +
                          ' gateway_user=' + str(match.id if match else 'missing') +
                          ' telegram_linked=' + str(connected).lower())
                print('odoo_request_count=' + str(len(state['requests'])) +
                      ' decision_entry_count=' + str(len(state['entries'])))
                for entry in state['entries']:
                    print('decision_rule_id=' + str(entry.get('rule_id')) +
                          ' decision_user_id=' + str(entry.get('user_id')) +
                          ' approved=' + str(entry.get('approved')))
                for request in state['requests']:
                    print('odoo_request_id=' + str(request['id']) +
                          ' rule_id=' + str(request['rule_id'][0]))
                old_deliveries = db.query(QuoteApprovalDelivery).filter_by(
                    order_id=link.order_id, rule_id=rule['id']).all()
                for delivery in old_deliveries:
                    recipient = db.get(User, delivery.approver_user_id)
                    print('telegram_delivery_order=' + str(link.order_id) +
                          ' approver_odoo_id=' + str(recipient.odoo_uid if recipient else 'missing') +
                          ' status=' + delivery.status)
            approval = QuotationApproval(client, user.odoo_uid, secret, link.company_id)
            former_name = os.environ.get('FORMER_APPROVER_NAME', '').strip()
            old_person = approval.call('res.users', 'search_read',
                [[('name', 'ilike', former_name)]], fields=['id', 'name']) if former_name else []
            print('former_name_matches=' + ','.join(
                str(person['id']) + ':' + person['name'] for person in old_person))
            fields = approval.call('studio.approval.request', 'fields_get', [],
                attributes=['type'])
            identity_fields = [name for name in fields if 'user' in name or 'approver' in name]
            print('request_identity_fields=' + ','.join(sorted(identity_fields)))
            request_fields = ['id', 'rule_id', 'res_id'] + identity_fields
            requests = approval.call('studio.approval.request', 'search_read',
                [[('rule_id', 'in', [rule['id'] for rule in state['rules']])]],
                fields=request_fields)
            print('all_rule_requests=' + str(len(requests)))
            request_orders = approval.call('sale.order', 'search_read',
                [[('id', 'in', [request['res_id'] for request in requests])]],
                fields=['id', 'name', 'state']) if requests else []
            order_names = {item['id']: item['name'] for item in request_orders}
            for old_request in requests:
                identity = {name: old_request.get(name) for name in identity_fields}
                print('request_id=' + str(old_request['id']) +
                      ' order_id=' + str(old_request['res_id']) +
                      ' order_name=' + str(order_names.get(old_request['res_id'], 'unreadable')) +
                      ' identity=' + str(identity))
            former_ids = [person['id'] for person in old_person]
            if former_ids and requests:
                activities = approval.call('mail.activity', 'search_read', [[
                    ('res_model', '=', 'sale.order'),
                    ('res_id', 'in', [request['res_id'] for request in requests]),
                    ('user_id', 'in', former_ids)]], fields=['id', 'res_id', 'user_id',
                        'summary', 'activity_type_id'])
                print('former_approver_pending_activities=' + str(len(activities)))
                for activity in activities:
                    print('former_activity_id=' + str(activity['id']) +
                          ' order_id=' + str(activity['res_id']) +
                          ' order_name=' + str(order_names.get(activity['res_id'], 'unreadable')) +
                          ' user_id=' + str(activity['user_id'][0]) +
                          ' summary=' + str(activity.get('summary') or '') +
                          ' type=' + str(activity.get('activity_type_id') or ''))
            all_deliveries = db.query(QuoteApprovalDelivery).filter_by(
                rule_id=state['rules'][0]['id']).all()
            print('all_gateway_deliveries=' + str(len(all_deliveries)))
            for delivery in all_deliveries:
                recipient = db.get(User, delivery.approver_user_id)
                print('delivery_order=' + str(delivery.order_id) +
                      ' recipient_odoo_id=' + str(recipient.odoo_uid if recipient else 'missing') +
                      ' status=' + delivery.status)
            break
        except Exception as exc:
            print('probe_error=' + type(exc).__name__)
