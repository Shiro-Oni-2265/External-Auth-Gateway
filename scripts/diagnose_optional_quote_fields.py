"""Read-only sale-order field metadata probe. Never prints credentials."""
from sqlalchemy.orm import sessionmaker
from app.config import Settings
from app.db import create_app_engine
from app.models import User
from app.odoo.client import OdooClient
from app.quotations.optional import OPTIONAL_FIELDS
from app.quotations.service import QuotationService
from app.quotations.tracking import QuotationRecordLink
from app.security import decrypt_secret

settings = Settings()
sf = sessionmaker(bind=create_app_engine(settings.DATABASE_URL))
with sf() as db:
    link = db.query(QuotationRecordLink).filter_by(order_id=99).first()
    if not link:
        print('sale_link_unavailable')
    else:
        user = db.get(User, link.user_id)
        secret = decrypt_secret(user.credential.encrypted_secret, settings.ENCRYPTION_KEY)
        client = OdooClient(user.tenant, user.database)
        context = {'lang': 'vi_VN', 'allowed_company_ids': [link.company_id], 'force_company': link.company_id}
        for model in ('sale.order', 'sale.order.line'):
            fields = client.execute(user.odoo_uid, secret, model, 'fields_get', [],
                {'attributes': ['string', 'type', 'relation', 'readonly', 'required', 'selection', 'compute', 'store'], 'context': context})
            print('MODEL', model, 'field_count', len(fields))
            for name, spec in sorted(fields.items()):
                label = str(spec.get('string') or '')
                key = (name + ' ' + label).casefold()
                tokens = ('user_id', 'team_id', 'signature', 'online', 'client_order_ref', 'tag', 'maintenance',
                    'warehouse', 'incoterm', 'delivery', 'commitment', 'fiscal', 'payment_method', 'origin',
                    'x_', 'warranty', 'policy', 'carrier', 'shipping', 'picking', 'prepayment',
                    'opportunity', 'campaign', 'medium', 'source', 'chữ ký', 'thanh toán', 'bảo trì', 'kho hàng',
                    'vận chuyển', 'giao hàng', 'thẻ', 'cơ hội', 'chiến dịch', 'phương tiện', 'nguồn')
                if any(token in key for token in tokens):
                    print(name, '|', label, '|', spec.get('type'), '|', spec.get('relation'),
                          '|readonly=', spec.get('readonly'), '|required=', spec.get('required'),
                          '|compute=', bool(spec.get('compute')), '|store=', spec.get('store'),
                          '|selection=', spec.get('selection') if spec.get('type') == 'selection' else '')
            rights = client.execute(user.odoo_uid, secret, model, 'check_access_rights', ['write', False], {'context': context})
            print('write_right', model, rights)
        for model in ('res.users', 'crm.team', 'crm.tag', 'stock.warehouse', 'account.incoterms',
                      'account.fiscal.position', 'account.payment.method.line', 'crm.lead',
                      'utm.campaign', 'utm.medium', 'utm.source'):
            try:
                schema = client.execute(user.odoo_uid, secret, model, 'fields_get', [],
                    {'attributes': ['type'], 'context': context})
                domain = [('company_ids', 'in', [link.company_id])] if model == 'res.users' else (
                    ['|', ('company_id', '=', False), ('company_id', '=', link.company_id)]
                    if 'company_id' in schema else [])
                if model == 'crm.lead' and 'type' in schema:
                    domain.append(('type', '=', 'opportunity'))
                rows = client.execute(user.odoo_uid, secret, model, 'search_read', [domain],
                    {'fields': ['id', 'display_name'], 'limit': 5, 'context': context})
                print('catalog', model, 'sample_count', len(rows))
            except Exception as exc:
                print('catalog', model, 'error_type', type(exc).__name__)
        try:
            defaults = client.execute(user.odoo_uid, secret, 'sale.order', 'default_get',
                [['require_payment', 'require_signature', 'picking_policy', 'prepayment_percent']],
                {'context': context})
            print('optional_defaults', defaults)
        except Exception as exc:
            print('optional_defaults_error', type(exc).__name__)
        service = QuotationService(client, user.odoo_uid, secret)
        for field, (_, kind, _) in OPTIONAL_FIELDS.items():
            try:
                spec = service.optional_spec(field, link.company_id)
                count = len(service.optional_candidates(field, company_id=link.company_id)['items']) if kind in ('many2one', 'many2many') and spec['available'] else '-'
                print('deployed_optional', field, 'available', spec['available'], 'sample_count', count)
            except Exception as exc:
                print('deployed_optional', field, 'error_type', type(exc).__name__)
