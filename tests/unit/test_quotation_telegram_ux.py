"""Quotation Telegram presentation across the Gateway queue and Agent contract."""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, TelegramConnection, TelegramUpdate, User
from app.telegram.client import TelegramClient, agent_delivery_chunks, normalize_agent_response
from app.telegram.service import TelegramService
from app.telegram.worker import TelegramAIWorker


class FakeTelegram:
    def __init__(self):
        self.events = []

    def send_message(self, chat_id, text, **kwargs):
        self.events.append(('send', chat_id, text, kwargs))
        return {'message_id': 900 + len(self.events)}

    def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.events.append(('edit', chat_id, message_id, text, kwargs))
        return True

    def send_document(self, chat_id, filename, content, **kwargs):
        self.events.append(('document', chat_id, filename, content, kwargs))
        return {'message_id': 900 + len(self.events)}

    def answer_callback_query(self, callback_id, text=None):
        self.events.append(('answer', callback_id, text))

    def clear_inline_keyboard(self, chat_id, message_id):
        self.events.append(('clear', chat_id, message_id))


def setup_queue():
    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    with sf() as db:
        db.add(User(id=1, tenant='https://odoo.invalid', database='db', odoo_uid=10,
                    login='sale', name='Sale', active=True))
        db.add(TelegramConnection(user_id=1, telegram_user_id=101, private_chat_id=101,
                                  binding_id='bind-sale', status='connected'))
        db.commit()
    telegram = FakeTelegram()
    service = TelegramService(sf, telegram, 'TestBot', 'secret', enable_ai_forwarding=True)
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN='fake', AI_AGENT_BASE_URL='http://agent.invalid',
                               GATEWAY_TO_AGENT_SECRET='mock-secret')
    return sf, telegram, service, TelegramAIWorker(settings, sf, telegram)


def test_wait_precedes_agent_result_and_duplicate_update_has_one_wait(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    update = {'update_id': 501, 'message': {'chat': {'id': 101, 'type': 'private'},
              'from': {'id': 101, 'is_bot': False}, 'text': 'tạo báo giá'}}
    assert service.ingest_update(update)['status'] == 'ok'
    assert service.ingest_update(update)['duplicate'] is True

    class Response:
        status_code = 200
        def json(self):
            return {'request_id': 'tg-501', 'messages': ['CẦN BỔ SUNG:\n- BẢNG GIÁ']}

    def call_agent(*_args, **_kwargs):
        assert len([event for event in telegram.events if event[0] == 'send']) == 1
        assert telegram.events[0][2] == 'Đang xử lý yêu cầu, bạn vui lòng đợi trong giây lát…'
        return Response()

    monkeypatch.setattr('app.telegram.worker.httpx.post', call_agent)
    assert worker.process_pending_once() == 1
    assert [event[0] for event in telegram.events] == ['send', 'edit']
    assert telegram.events[1][3] == 'CẦN BỔ SUNG:\n- BẢNG GIÁ'
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=501).one()
        assert row.status == 'processed' and row.delivery_status == 'delivered'
        assert json.loads(row.payload)['_progress_message_id'] == 901


def test_optional_callback_acknowledges_before_queue_and_stays_private():
    sf, telegram, service, _ = setup_queue()
    callback = {'update_id': 502, 'callback_query': {
        'id': 'callback-1', 'data': 'qskip:' + 'a' * 24,
        'from': {'id': 101, 'is_bot': False},
        'message': {'message_id': 44, 'chat': {'id': 101, 'type': 'private'}}}}
    assert service.ingest_update(callback)['status'] == 'ok'
    assert telegram.events[0][0] == 'answer'
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=502).one()
        assert json.loads(row.payload)['message']['text'] == '/quote_skip ' + 'a' * 24
    wrong = {**callback, 'update_id': 503, 'callback_query': {
        **callback['callback_query'], 'from': {'id': 202, 'is_bot': False}}}
    assert service.ingest_update(wrong)['status'] == 'ignored'
    with sf() as db:
        assert db.query(TelegramUpdate).filter_by(update_id=503).count() == 0


def test_confirmation_labels_and_optional_button_preserve_callback_contract():
    confirmation = normalize_agent_response({
        'messages': ['Chờ xác nhận tạo báo giá'],
        'confirmation_buttons': {'0': 'c_abcdef12'},
        'confirmation_labels': {'0': ['Tạo báo giá này', 'Huỷ tạo báo giá']},
    })
    chunk = agent_delivery_chunks(confirmation, lambda text: [text])[0]
    assert chunk['confirmation_id'] == 'c_abcdef12'
    assert chunk['confirmation_labels'] == ['Tạo báo giá này', 'Huỷ tạo báo giá']
    optional = normalize_agent_response({'messages': ['Chọn các mục muốn bổ sung'],
        'confirmation_buttons': {}, 'inline_buttons': {'0': [[
            {'text': 'Bỏ qua', 'callback_data': 'qskip:' + 'b' * 24}]]}})
    assert agent_delivery_chunks(optional, lambda text: [text])[0]['inline_keyboard'][0][0]['callback_data'] == 'qskip:' + 'b' * 24


def test_timeout_finishes_wait_message_without_sending_second_wait(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    update = {'update_id': 504, 'message': {'chat': {'id': 101, 'type': 'private'},
              'from': {'id': 101, 'is_bot': False}, 'text': 'kiểm tra báo giá'}}
    service.ingest_update(update)

    def timeout(*_args, **_kwargs):
        raise httpx.ReadTimeout('mock timeout')

    monkeypatch.setattr('app.telegram.worker.httpx.post', timeout)
    for attempt in range(3):
        assert worker.process_pending_once() == 1
        if attempt < 2:
            with sf() as db:
                row = db.query(TelegramUpdate).filter_by(update_id=504).one()
                assert row.status == 'retry_wait'
                row.retry_at = datetime.now(UTC) - timedelta(seconds=1)
                db.commit()
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=504).one()
        assert row.status == 'failed'
    waits = [event for event in telegram.events if event[0] == 'send' and
             event[2] == 'Đang xử lý yêu cầu, bạn vui lòng đợi trong giây lát…']
    assert len(waits) == 1
    assert any(event[0] == 'edit' and 'quá thời gian chờ' in event[3] for event in telegram.events)


def test_pdf_result_sends_file_then_updates_wait_message(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 505, 'message': {'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'xem PDF báo giá'}})

    class Response:
        status_code = 200
        def json(self):
            return {'request_id': 'tg-505', 'messages': [],
                    'attachments': [{'artifact_id': 'mock-artifact', 'filename': 'S00097.pdf',
                                     'content_type': 'application/pdf'}]}

    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    monkeypatch.setattr('app.reporting.artifacts.revalidate_for_delivery', lambda *_args, **_kwargs: None)
    monkeypatch.setattr('app.reporting.artifacts.load_artifact', lambda *_args, **_kwargs:
                        {'filename': 'S00097.pdf', 'content': b'%PDF-1.7', 'content_type': 'application/pdf'})
    assert worker.process_pending_once() == 1
    assert [event[0] for event in telegram.events] == ['send', 'document', 'edit']
    assert telegram.events[-1][3] == 'Đã xử lý yêu cầu. File đã được gửi bên dưới.'


def test_failed_text_edit_sends_result_and_closes_wait_when_retry_edit_succeeds(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 506, 'message': {'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'trạng thái báo giá'}})
    edits = [False, True]

    def edit(chat_id, message_id, text, **kwargs):
        telegram.events.append(('edit', chat_id, message_id, text, kwargs))
        return edits.pop(0)

    telegram.edit_message_text = edit

    class Response:
        status_code = 200
        def json(self):
            return {'request_id': 'tg-506', 'messages': ['Báo giá đang ở trạng thái nháp.']}

    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    assert worker.process_pending_once() == 1
    assert [event[0] for event in telegram.events] == ['send', 'edit', 'send', 'edit']
    assert telegram.events[-1][3] == 'Đã xử lý yêu cầu. Kết quả được gửi ở tin tiếp theo.'


def test_quotation_confirmation_transport_changes_only_its_two_labels(monkeypatch):
    payloads = []

    class Response:
        status_code = 200
        def json(self):
            return {'ok': True, 'result': {'message_id': len(payloads)}}

    def send(_url, json, **_kwargs):
        payloads.append(json)
        return Response()

    monkeypatch.setattr('app.telegram.client.httpx.post', send)
    client = TelegramClient('mock-token')
    client.send_message(101, 'Xem trước', confirmation_id='c_abcdef12',
                        confirmation_labels=['Tạo báo giá này', 'Huỷ tạo báo giá'])
    client.send_message(101, 'Hành động khác', confirmation_id='c_abcdef34')
    first, second = [item['reply_markup']['inline_keyboard'][0] for item in payloads]
    assert [button['text'] for button in first] == ['Tạo báo giá này', 'Huỷ tạo báo giá']
    assert [button['callback_data'] for button in first] == ['confirm:c_abcdef12', 'cancel:c_abcdef12']
    assert [button['text'] for button in second] == ['Xác nhận', 'Từ chối']
