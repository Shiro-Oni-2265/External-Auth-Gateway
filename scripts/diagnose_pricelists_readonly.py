"""Read-only pricelist lookup under the linked sale account; no credentials printed."""
from sqlalchemy.orm import sessionmaker
from app.config import Settings
from app.db import create_app_engine
from app.models import User
from app.odoo.client import OdooClient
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
        service = QuotationService(OdooClient(user.tenant, user.database), user.odoo_uid, secret)
        schema = service._schema('product.pricelist')
        print('gateway_user_id', user.id, 'sale_uid', user.odoo_uid, 'company', link.company_id,
              'has_company_field', 'company_id' in schema, 'has_active_field', 'active' in schema)
        for label, query in [('short_vi', 'b\u1ec7nh vi\u1ec7n'),
                             ('full_vi', 'Gi\u00e1 cho KH b\u1ec7nh vi\u1ec7n (VND)'),
                             ('unaccented', 'benh vien'), ('all', '')]:
            result = service.lookup('pricelists', query, link.company_id, limit=20)
            print(label, 'count', len(result['items']), 'unique', result.get('unique_query_match'),
                  'exact', result.get('exact_match_unique'))
            for row in result['items']:
                print('item', row['id'], repr(row.get('name')), repr(row.get('display_name')),
                      repr(row.get('company_id')))
            if label == 'short_vi' and result['items']:
                current_id = result['items'][0]['id']
                status = service._rpc('product.pricelist', 'search_read',
                    [[('id', '=', current_id)]], link.company_id,
                    fields=['id', 'active', 'company_id'], limit=1)
                print('short_record_active', status[0].get('active') if status else 'unreadable')
