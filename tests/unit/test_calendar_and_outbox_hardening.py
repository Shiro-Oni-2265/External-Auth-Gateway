"""Regression tests for Phase E: calendar conflict account pinning and durable outbox delivery."""
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.calendar.reminders import ReminderService, enqueue_approval_notice
from app.calendar.service import CalendarSyncService
from app.models import (
    Base,
    CalendarPair,
    GoogleAccountSelection,
    GoogleConnection,
    OdooCredential,
    Outbox,
    TelegramConnection,
    User,
)
from app.security import encrypt_secret
from app.telegram.client import RateLimitError


@pytest.fixture
def phase_e_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase_e.db'}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    yield sf
    engine.dispose()


def _seed_calendar_user(sf, fernet_key, *, status_a="connected", sub_a="sub-a", pair_account_id="auto"):
    now = datetime.now(UTC)
    with sf.begin() as db:
        u = User(id=1, tenant="https://odoo.example.com", database="db1", odoo_uid=10, login="u1", name="U1", tz="Asia/Bangkok")
        db.add(u)
        db.add(OdooCredential(user_id=1, credential_kind="api_key", encrypted_secret=encrypt_secret("secret", fernet_key)))
        conn_a = GoogleConnection(
            id=10, user_id=1, google_sub=sub_a, email="a@example.com",
            scopes="https://www.googleapis.com/auth/calendar",
            encrypted_access_token=encrypt_secret("tok-a", fernet_key),
            status=status_a, expires_at=now + timedelta(hours=1),
        )
        conn_b = GoogleConnection(
            id=20, user_id=1, google_sub="sub-b", email="b@example.com",
            scopes="https://www.googleapis.com/auth/calendar",
            encrypted_access_token=encrypt_secret("tok-b", fernet_key),
            status="connected", expires_at=now + timedelta(hours=1),
        )
        db.add_all([conn_a, conn_b])
        # Account B is currently ACTIVE!
        db.add(GoogleAccountSelection(user_id=1, active_account_id=20))
        pair = CalendarPair(
            id=100, user_id=1,
            google_account_id=10 if pair_account_id == "auto" else pair_account_id,
            google_subject="sub-a",
            google_calendar_id="primary",
            odoo_event_id=500,
            google_event_id="g-ev-1",
            google_etag='"etag-1"',
            status="conflict",
        )
        db.add(pair)
    return 1, 100


def test_calendar_resolve_conflict_uses_pair_account_not_active_account(phase_e_db, fernet_key):
    user_id, pair_id = _seed_calendar_user(phase_e_db, fernet_key)
    odoo = MagicMock()
    odoo.execute.return_value = [{
        "id": 500, "name": "Standup", "start": "2026-12-02 02:00:00",
        "stop": "2026-12-02 03:00:00", "allday": False, "description": "", "location": "",
    }]
    google = MagicMock()
    google.update_calendar_event.return_value = {"id": "g-ev-1", "etag": '"etag-2"'}
    google.get_calendar_event.return_value = {
        "id": "g-ev-1", "etag": '"etag-3"', "summary": "Standup G",
        "start": {"dateTime": "2026-12-02T09:00:00+07:00"},
        "end": {"dateTime": "2026-12-02T10:00:00+07:00"},
    }

    svc = CalendarSyncService(phase_e_db, odoo, google, fernet_key)
    svc.resolve_conflict(user_id, pair_id, "odoo")
    assert google.update_calendar_event.call_args.kwargs.get("google_account_id") == 10

    svc.resolve_conflict(user_id, pair_id, "google")
    assert google.get_calendar_event.call_args.kwargs.get("google_account_id") == 10


def test_calendar_resolve_conflict_rejects_disconnected_account(phase_e_db, fernet_key):
    user_id, pair_id = _seed_calendar_user(phase_e_db, fernet_key, status_a="disconnected")
    odoo = MagicMock()
    google = MagicMock()
    svc = CalendarSyncService(phase_e_db, odoo, google, fernet_key)
    with pytest.raises(ValueError, match="ngắt kết nối|liên kết"):
        svc.resolve_conflict(user_id, pair_id, "odoo")
    google.update_calendar_event.assert_not_called()


def test_calendar_resolve_conflict_legacy_pair_unique_vs_missing_subject(phase_e_db, fernet_key):
    # Unique connected match by google_subject -> resolves to account 10 and pins it
    user_id, pair_id = _seed_calendar_user(phase_e_db, fernet_key, pair_account_id=None)
    odoo = MagicMock()
    odoo.execute.return_value = [{
        "id": 500, "name": "Standup", "start": "2026-12-02 02:00:00",
        "stop": "2026-12-02 03:00:00", "allday": False, "description": "", "location": "",
    }]
    google = MagicMock()
    google.update_calendar_event.return_value = {"id": "g-ev-1", "etag": '"etag-2"'}
    svc = CalendarSyncService(phase_e_db, odoo, google, fernet_key)
    svc.resolve_conflict(user_id, pair_id, "odoo")
    assert google.update_calendar_event.call_args.kwargs.get("google_account_id") == 10
    with phase_e_db() as db:
        assert db.get(CalendarPair, pair_id).google_account_id == 10

    # Unmatched legacy subject -> requires relink
    with phase_e_db.begin() as db:
        p = db.get(CalendarPair, pair_id)
        p.google_account_id = None
        p.google_subject = "unknown-sub"
    with pytest.raises(ValueError, match="liên kết"):
        svc.resolve_conflict(user_id, pair_id, "odoo")


def test_outbox_conditional_claim_stale_sending_rate_limit_and_binding_check(phase_e_db):
    now = datetime.now(UTC)
    with phase_e_db.begin() as db:
        db.add(User(id=1, tenant="t", database="d", odoo_uid=1, login="u1", name="U1"))
        db.add(TelegramConnection(user_id=1, telegram_user_id=999, private_chat_id=999, binding_id="bind-v1", status="connected"))
        # 1. Stale 'sending' row (crashed 5 minutes ago) -> MUST transition to delivery_unknown, NOT resend!
        db.add(Outbox(
            id=1, user_id=1, dedup_key="crashed-1", message_type="reminder",
            payload="Old crashed msg", status="sending", attempts=0,
            next_attempt_at=now - timedelta(minutes=5),
            created_at=now - timedelta(minutes=5), updated_at=now - timedelta(minutes=5),
        ))
        # 2. Normal pending row
        db.add(Outbox(
            id=2, user_id=1, dedup_key="pending-1", message_type="reminder",
            payload="Fresh msg", status="pending", attempts=0,
            next_attempt_at=now - timedelta(seconds=1),
        ))
        # 3. Pending row with stale binding_id (binding changed!)
        db.add(Outbox(
            id=3, user_id=1, dedup_key="binding-changed-1", message_type="approval_notice",
            payload="Wrong binding msg", status="pending", attempts=0,
            next_attempt_at=now - timedelta(seconds=1),
            binding_id="old-binding",
        ))

    tg = MagicMock()
    svc = ReminderService(phase_e_db, tg, odoo_client=MagicMock(), encryption_key="")
    sent = svc.deliver_due(now)
    assert sent == 1
    tg.send_message.assert_called_once_with(chat_id=999, text="Fresh msg")

    with phase_e_db() as db:
        assert db.get(Outbox, 1).status == "delivery_unknown"
        assert db.get(Outbox, 2).status == "sent"
        assert db.get(Outbox, 3).status == "failed"

    # 4. RateLimitError returns to pending with retry_after
    with phase_e_db.begin() as db:
        db.add(Outbox(
            id=4, user_id=1, dedup_key="rl-1", message_type="reminder",
            payload="Rate limited", status="pending", attempts=0,
            next_attempt_at=now - timedelta(seconds=1),
        ))
    tg_rl = MagicMock()
    tg_rl.send_message.side_effect = RateLimitError("Too many requests", retry_after=30)
    svc_rl = ReminderService(phase_e_db, tg_rl, odoo_client=MagicMock(), encryption_key="")
    assert svc_rl.deliver_due(now) == 0
    with phase_e_db() as db:
        row = db.get(Outbox, 4)
        assert row.status == "pending"
        assert row.attempts == 1


def test_approval_notifications_use_durable_outbox_with_unique_event_key(phase_e_db):
    now = datetime.now(UTC)
    with phase_e_db.begin() as db:
        db.add(User(id=1, tenant="t", database="d", odoo_uid=1, login="u1", name="U1"))
        db.add(TelegramConnection(user_id=1, telegram_user_id=999, private_chat_id=999, binding_id="bind-v1", status="connected"))

    # Enqueue same event twice -> deduplicated to 1 outbox row!
    assert enqueue_approval_notice(phase_e_db, user_id=1, event_key="po:50:entry:100", payload="PO050 approved", binding_id="bind-v1") is True
    assert enqueue_approval_notice(phase_e_db, user_id=1, event_key="po:50:entry:100", payload="PO050 approved", binding_id="bind-v1") is False

    with phase_e_db() as db:
        rows = db.query(Outbox).filter_by(message_type="approval_notice").all()
        assert len(rows) == 1
        assert rows[0].status == "pending"
        assert rows[0].binding_id == "bind-v1"

    tg = MagicMock()
    svc = ReminderService(phase_e_db, tg, odoo_client=MagicMock(), encryption_key="")
    assert svc.deliver_due(now + timedelta(seconds=1)) == 1
    tg.send_message.assert_called_once_with(chat_id=999, text="PO050 approved")
