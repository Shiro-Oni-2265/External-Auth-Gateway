"""Regression tests for Phase C: purchase confirmation, Studio approval, commercial snapshots, and durable ledger."""
from types import SimpleNamespace
import json
import time

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.business.models import BusinessPreparation, PurchaseApprovalToken
from app.business.purchase_approval import (
    PurchaseStudioApproval,
    _save_review,
    decide_purchase_approval,
    submit_purchase_approval,
)
from app.config import Settings
from app.models import ActionOperation, Base, User
from app.odoo.client import OdooAccessError, OdooError, OdooNetworkError
from app.reporting.schemas import TelegramScope


class FakePurchaseClient:
    def __init__(self, *, po_record, po_lines, studio_spec=None, studio_error=None, decide_error=None,
                 studio_requests=None, studio_entries=None):
        self.po_record = dict(po_record)
        self.po_lines = [dict(l) for l in po_lines]
        self.studio_spec = studio_spec
        self.studio_error = studio_error
        self.decide_error = decide_error
        self.studio_requests = list(studio_requests or [])
        self.studio_entries = list(studio_entries or [])
        self.calls = []
        self.set_approval_calls = []

    def studio_approval_spec(self, uid, secret, record_id, method, company_id, model="purchase.order"):
        self.calls.append(("studio_approval_spec", model, record_id, method, company_id))
        if self.studio_error is not None:
            raise self.studio_error
        return self.studio_spec

    def execute(self, uid, secret, model, method, args=None, kwargs=None):
        args = args or []
        kwargs = kwargs or {}
        self.calls.append((model, method, args, kwargs))
        if method == "check_access_rights":
            return True
        if model == "purchase.order" and method == "search_read":
            return [dict(self.po_record)]
        if model == "purchase.order" and method == "read":
            return [dict(self.po_record)]
        if model == "purchase.order.line" and method in ("search_read", "read"):
            return [dict(l) for l in self.po_lines]
        if model == "purchase.order" and method == "fields_get":
            return {
                "id": {"type": "integer"}, "name": {"type": "char"}, "state": {"type": "selection"},
                "partner_id": {"type": "many2one"}, "currency_id": {"type": "many2one"},
                "company_id": {"type": "many2one"}, "amount_total": {"type": "monetary"},
                "date_planned": {"type": "datetime"}, "order_line": {"type": "one2many"},
                "write_date": {"type": "datetime"},
            }
        if model == "purchase.order.line" and method == "fields_get":
            return {
                "id": {"type": "integer"}, "sequence": {"type": "integer"}, "product_id": {"type": "many2one"},
                "product_qty": {"type": "float"}, "product_uom": {"type": "many2one"},
                "price_unit": {"type": "float"}, "taxes_id": {"type": "many2many"},
                "discount": {"type": "float"}, "date_planned": {"type": "datetime"},
                "write_date": {"type": "datetime"},
            }
        if model == "studio.approval.request" and method == "search_read":
            return list(self.studio_requests)
        if model == "studio.approval.request" and method == "create":
            req_data = args[0]
            new_req = {"id": len(self.studio_requests) + 1, "rule_id": [req_data["rule_id"], "Rule"], "res_id": req_data["res_id"]}
            self.studio_requests.append(new_req)
            return new_req["id"]
        if model == "studio.approval.rule" and method == "check_approval":
            self.studio_requests.append({"id": 99, "rule_id": [1, "Rule 1"], "res_id": self.po_record["id"]})
            return {"approved": False}
        if model == "studio.approval.rule" and method == "set_approval":
            if self.decide_error is not None:
                raise self.decide_error
            rule_ids = args[0]
            approved = kwargs.get("approved")
            for rid in rule_ids:
                self.set_approval_calls.append((rid, approved))
                self.studio_entries.append({
                    "id": len(self.studio_entries) + 100,
                    "rule_id": [rid, f"Rule {rid}"],
                    "approved": approved,
                    "user_id": [uid, "Approver"],
                })
                # Keep studio_spec entries in sync
                if isinstance(self.studio_spec, dict) and "purchase.order" in self.studio_spec:
                    for key, val in self.studio_spec["purchase.order"]:
                        if key == [self.po_record["id"], "button_confirm", False]:
                            val["entries"] = list(self.studio_entries)
            return True
        if model == "mail.activity" and method == "search_read":
            return []
        if model == "ir.model" and method == "search_read":
            return []
        if model == "res.users" and method == "search_read":
            return [{"id": uid, "name": "Approver"}]
        if model == "purchase.order" and method == "button_confirm":
            self.po_record["state"] = "purchase"
            return True
        return []


class FakePurchaseContext:
    def __init__(self, client, *, user_id=1, odoo_uid=10, company_ids=None):
        self.user = SimpleNamespace(
            id=user_id, odoo_uid=odoo_uid, name="Test User", login="test@example.com",
            tenant="https://odoo.example.com", database="odoo_db",
        )
        self.service = SimpleNamespace(client=client)
        self.secret = "sec"
        self.company_ids = company_ids or [1]
        self.default_company_id = self.company_ids[0]
        self.active_company_ids = [self.default_company_id]
        self._meta = {}

    def selected_companies(self, requested):
        chosen = requested or [self.default_company_id]
        if not set(chosen).issubset(self.company_ids):
            raise HTTPException(403, "Công ty không thuộc phạm vi tài khoản Odoo.")
        self.active_company_ids = chosen
        return chosen

    def call(self, model, method, args=None, kwargs=None):
        return self.service.client.execute(self.user.odoo_uid, self.secret, model, method, args or [], kwargs or {})

    def read_fields(self, model):
        if model not in self._meta:
            self._meta[model] = self.call(model, "fields_get", [], {})
        return self._meta[model]


@pytest.fixture
def purchase_env(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'purchase_c.db'}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    with sf.begin() as db:
        db.add(User(id=1, tenant="https://odoo.example.com", database="odoo_db", odoo_uid=10, login="u1", name="User 1"))
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        ENABLE_BUSINESS_ACTIONS=True,
        ENABLE_BUSINESS_PURCHASES=True,
        TELEGRAM_BOT_TOKEN="",
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings, session_factory=sf)))
    yield request, sf, settings
    engine.dispose()


def _base_po():
    po = {
        "id": 50, "name": "PO00050", "state": "draft",
        "partner_id": [7, "Supplier A"], "currency_id": [1, "VND"], "company_id": [1, "Company 1"],
        "amount_total": 1000.0, "date_planned": "2026-12-10 00:00:00",
        "order_line": [501], "write_date": "2026-12-01 01:00:00",
    }
    lines = [{
        "id": 501, "sequence": 10, "product_id": [99, "Laptop"], "product_qty": 2.0,
        "product_uom": [1, "Units"], "price_unit": 500.0, "taxes_id": [3],
        "discount": 0.0, "date_planned": "2026-12-10 00:00:00", "write_date": "2026-12-01 01:00:00",
    }]
    return po, lines


def _studio_spec(order_id, rules, entries=None):
    return {
        "purchase.order": [
            ([order_id, "button_confirm", False], {
                "rules": [r["id"] for r in rules],
                "entries": list(entries or []),
            })
        ],
        "all_rules": {str(r["id"]): r for r in rules},
    }


def _scope():
    return TelegramScope(telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1")


def _seed_token(sf, ctx, *, token, role="approver", save_review=True, legacy_no_fingerprint=False):
    with sf.begin() as db:
        db.add(PurchaseApprovalToken(
            token=token, role=role, user_id=1, tenant=ctx.user.tenant, database=ctx.user.database,
            chat_id=100, telegram_binding_id="bind-1", order_id=50, order_name="PO00050",
            company_id=1, active=1, created_at=time.time(),
        ))
        if save_review:
            _save_review(db, ctx, token=token, user_id=1, scope=_scope(), order_id=50, company_id=1)
        elif legacy_no_fingerprint:
            now = time.time()
            db.add(BusinessPreparation(
                id="pr_" + token, user_id=1, tenant=ctx.user.tenant, database=ctx.user.database,
                binding_id="bind-1", chat_id="100", action="purchase.review",
                data_json=json.dumps([{"model": "purchase.order", "id": 50, "write_date": "2026-12-01 01:00:00"}]),
                created_at=now, expires_at=now + 3600,
            ))


def test_studio_inspect_blocks_on_network_permission_or_invalid_response():
    po, lines = _base_po()
    for err in (OdooNetworkError("timeout"), OdooAccessError("denied"), OdooError("unexpected")):
        client = FakePurchaseClient(po_record=po, po_lines=lines, studio_error=err)
        ctx = FakePurchaseContext(client)
        adapter = PurchaseStudioApproval(ctx, 1)
        with pytest.raises(OdooError):
            adapter.inspect(50)

    # Malformed non-dict response must also raise (never silently return no_rules)
    bad_client = FakePurchaseClient(po_record=po, po_lines=lines, studio_spec="invalid")
    with pytest.raises(OdooError):
        PurchaseStudioApproval(FakePurchaseContext(bad_client), 1).inspect(50)

    # Valid empty spec returns no_rules
    empty_client = FakePurchaseClient(po_record=po, po_lines=lines, studio_spec={"purchase.order": [], "all_rules": {}})
    state = PurchaseStudioApproval(FakePurchaseContext(empty_client), 1).inspect(50)
    assert state["status"] == "no_rules"


def test_commercial_snapshot_detects_commercial_changes_and_ignores_chatter(purchase_env):
    request, sf, _ = purchase_env
    po, lines = _base_po()
    rules = [{"id": 1, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 10}]
    client = FakePurchaseClient(
        po_record=po, po_lines=lines,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [1, "L1"], "res_id": 50}],
    )
    ctx = FakePurchaseContext(client)

    # 1. Changing write_date (e.g. chatter post / approval activity) must NOT invalidate token
    tok_chatter = "a" * 24
    _seed_token(sf, ctx, token=tok_chatter, role="approver")
    client.po_record["write_date"] = "2026-12-01 09:59:59"
    res = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok_chatter, decision="approve")
    assert res["status"] == "completed"

    # 2. Changing price / qty / tax / discount / planned date / supplier / currency MUST invalidate token
    mutations = [
        lambda: client.po_lines[0].__setitem__("price_unit", 600.0),
        lambda: client.po_lines[0].__setitem__("product_qty", 5.0),
        lambda: client.po_lines[0].__setitem__("taxes_id", [3, 4]),
        lambda: client.po_lines[0].__setitem__("discount", 10.0),
        lambda: client.po_record.__setitem__("date_planned", "2026-12-20 00:00:00"),
        lambda: client.po_record.__setitem__("partner_id", [8, "Supplier B"]),
        lambda: client.po_record.__setitem__("currency_id", [2, "USD"]),
    ]
    for idx, mutate in enumerate(mutations):
        po2, lines2 = _base_po()
        c2 = FakePurchaseClient(
            po_record=po2, po_lines=lines2,
            studio_spec=_studio_spec(50, rules),
            studio_requests=[{"id": 1, "rule_id": [1, "L1"], "res_id": 50}],
        )
        ctx2 = FakePurchaseContext(c2)
        tok = f"{idx:024x}"
        _seed_token(sf, ctx2, token=tok, role="approver")
        # Apply mutation against c2
        client = c2
        mutate()
        out = decide_purchase_approval(request, ctx2, user_id=1, scope=_scope(), token=tok, decision="approve")
        assert out["status"] == "stale", f"Mutation #{idx} was not rejected as stale: {out}"
        assert not c2.set_approval_calls

    # 3. Legacy token missing commercial_fingerprint must require fresh preview
    tok_legacy = "e" * 24
    po3, lines3 = _base_po()
    c3 = FakePurchaseClient(
        po_record=po3, po_lines=lines3,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [1, "L1"], "res_id": 50}],
    )
    ctx3 = FakePurchaseContext(c3)
    _seed_token(sf, ctx3, token=tok_legacy, role="approver", save_review=False, legacy_no_fingerprint=True)
    out_legacy = decide_purchase_approval(request, ctx3, user_id=1, scope=_scope(), token=tok_legacy, decision="approve")
    assert out_legacy["status"] == "stale"
    assert not c3.set_approval_calls


def test_studio_branches_enforce_feature_flag_and_company(purchase_env):
    request, sf, settings = purchase_env
    po, lines = _base_po()
    rules = [{"id": 1, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 10}]
    client = FakePurchaseClient(
        po_record=po, po_lines=lines,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [1, "L1"], "res_id": 50}],
    )
    ctx = FakePurchaseContext(client)

    tok_req = "1" * 24
    tok_app = "2" * 24
    _seed_token(sf, ctx, token=tok_req, role="requester")
    _seed_token(sf, ctx, token=tok_app, role="approver")

    # Feature flag disabled -> Studio submit & approve must be blocked
    settings.ENABLE_BUSINESS_PURCHASES = False
    with pytest.raises(HTTPException) as exc1:
        submit_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok_req)
    assert exc1.value.status_code == 409
    with pytest.raises(HTTPException) as exc2:
        decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok_app, decision="approve")
    assert exc2.value.status_code == 409

    # Company changed / no longer allowed -> blocked
    settings.ENABLE_BUSINESS_PURCHASES = True
    ctx_other_company = FakePurchaseContext(client, company_ids=[2])
    with pytest.raises(HTTPException) as exc3:
        decide_purchase_approval(request, ctx_other_company, user_id=1, scope=_scope(), token=tok_app, decision="approve")
    assert exc3.value.status_code == 403


def test_multi_level_studio_approval_enforces_order_and_separates_confirm(purchase_env):
    request, sf, _ = purchase_env
    po, lines = _base_po()
    rules = [
        {"id": 10, "method": "button_confirm", "action_id": False, "can_validate": False, "sequence": 10},
        {"id": 20, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 20},
    ]
    client = FakePurchaseClient(
        po_record=po, po_lines=lines,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [10, "L1"], "res_id": 50}],
    )
    ctx = FakePurchaseContext(client)
    tok = "3" * 24
    _seed_token(sf, ctx, token=tok, role="approver")

    # Level 2 approver CANNOT skip Level 1
    out = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok, decision="approve")
    assert out["status"] == "error"
    assert not client.set_approval_calls

    # User with permission on BOTH Level 1 & Level 2 executes ONLY Level 1 (active step), NOT both!
    rules[0]["can_validate"] = True
    tok2 = "4" * 24
    _seed_token(sf, ctx, token=tok2, role="approver")
    out2 = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok2, decision="approve")
    assert out2["status"] == "completed"
    assert client.set_approval_calls == [(10, True)]
    assert not any(call[1] == "button_confirm" for call in client.calls)


def test_token_decision_idempotency_conflict_and_timeout_unknown_result(purchase_env):
    request, sf, _ = purchase_env
    po, lines = _base_po()
    rules = [{"id": 10, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 10}]
    client = FakePurchaseClient(
        po_record=po, po_lines=lines,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [10, "L1"], "res_id": 50}],
    )
    ctx = FakePurchaseContext(client)
    tok = "5" * 24
    _seed_token(sf, ctx, token=tok, role="approver")

    # 1. First approve succeeds with stable operation_id
    r1 = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok, decision="approve")
    assert r1["status"] == "completed"
    assert r1.get("operation_id") == f"purchase_token:{tok}"
    assert len(client.set_approval_calls) == 1

    # 2. Duplicate approve on same token returns saved state without re-calling Odoo
    r2 = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok, decision="approve")
    assert r2["status"] == "completed"
    assert r2.get("operation_id") == f"purchase_token:{tok}"
    assert len(client.set_approval_calls) == 1

    # 3. Conflicting decision (reject) on same token is rejected
    r3 = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok, decision="reject")
    assert r3["status"] == "conflict"
    assert r3.get("operation_id") == f"purchase_token:{tok}"
    assert len(client.set_approval_calls) == 1

    # 4. Timeout after dispatch -> unknown_result with operation_id; retry does NOT resend mutation
    po2, lines2 = _base_po()
    c_timeout = FakePurchaseClient(
        po_record=po2, po_lines=lines2,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [10, "L1"], "res_id": 50}],
        decide_error=OdooNetworkError("Read timed out after dispatch"),
    )
    ctx_timeout = FakePurchaseContext(c_timeout)
    tok_to = "6" * 24
    _seed_token(sf, ctx_timeout, token=tok_to, role="approver")

    t1 = decide_purchase_approval(request, ctx_timeout, user_id=1, scope=_scope(), token=tok_to, decision="approve")
    assert t1["status"] == "unknown_result"
    assert t1.get("operation_id") == f"purchase_token:{tok_to}"

    # Clear error to prove second click does NOT retry the mutation automatically
    c_timeout.decide_error = None
    t2 = decide_purchase_approval(request, ctx_timeout, user_id=1, scope=_scope(), token=tok_to, decision="approve")
    assert t2["status"] == "unknown_result"
    assert t2.get("operation_id") == f"purchase_token:{tok_to}"
    assert not c_timeout.set_approval_calls
