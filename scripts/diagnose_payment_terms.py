"""Read-only sale account payment term probe; prints no credentials."""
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
    links = db.query(QuotationRecordLink).filter_by(order_id=99).all()
    for link in links[:1]:
        user = db.get(User, link.user_id)
        if not user or not user.credential:
            print('sale_link_unavailable')
            break
        secret = decrypt_secret(user.credential.encrypted_secret, settings.ENCRYPTION_KEY)
        service = QuotationService(OdooClient(user.tenant, user.database), user.odoo_uid, secret)
        info = service._rpc('res.users', 'read', [[user.odoo_uid]], fields=['lang', 'company_id', 'company_ids'])[0]
        print('sale_uid=' + str(user.odoo_uid), 'lang=' + str(info.get('lang')), 'company_id=' + str(link.company_id))
        for language in (None, 'vi_VN', 'en_US'):
            kwargs = {'fields': ['id', 'name', 'display_name', 'company_id'], 'order': 'id asc', 'limit': 100}
            if language:
                kwargs['context'] = {'lang': language, 'allowed_company_ids': [link.company_id], 'force_company': link.company_id}
            rows = service.client.execute(user.odoo_uid, secret, 'account.payment.term', 'search_read', [[]], kwargs)
            print('language=' + str(language), 'count=' + str(len(rows)))
            for row in rows:
                print(str(row['id']) + '|' + str(row.get('name')) + '|' + str(row.get('company_id')))
        exact_vi = 'Thanh to\u00e1n ngay'
        domain = [('name', '=ilike', exact_vi)]
        found = service.client.execute(user.odoo_uid, secret, 'account.payment.term', 'search_read', [domain],
            {'fields': ['id', 'name'], 'context': {'lang': 'vi_VN',
             'allowed_company_ids': [link.company_id], 'force_company': link.company_id}})
        print('exact_vi_id=' + ','.join(str(row['id']) for row in found))
        for label, text in [('exact_vi', exact_vi), ('api_en', 'Immediate Payment'),
                            ('plain_vi', 'Thanh toan ngay'), ('synonym', 'tra ngay')]:
            result = service.lookup('payment_terms', text, link.company_id)
            print('catalog_' + label + '_first_id=' + str(result['items'][0]['id'] if result['items'] else 'none')
                  + ' exact=' + str(result.get('exact_match_unique')))
        break
    else:
        print('order_99_sale_link_unavailable')
