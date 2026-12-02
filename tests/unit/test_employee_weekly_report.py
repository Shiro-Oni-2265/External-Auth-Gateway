"""Regression tests for Phase B: employee_weekly reporting, permissions, and delivery."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.odoo.client import OdooAccessError, OdooError, OdooErrorCode, OdooNetworkError
from app.reporting.artifacts import validate_result_access
from app.reporting.engine import generate
from app.reporting.export import chat_summary, export_xlsx
from app.reporting.schemas import ReportRequest
from app.reporting.word_export import export_docx
from app.reporting.worker import LeaseLost


class FakeWeeklyContext:
    def __init__(self, *, employees=None, tasks=None, activities=None, sales=None, crm=None,
                 denied_models=None, fail_model=None, missing_fields=None,
                 visible_counts=None, company_ids=None):
        self.user = SimpleNamespace(odoo_uid=10, name="Requester User", login="req@example.com",
                                    tenant="t1", database="db1")
        self.company_ids = company_ids or [1, 2]
        self.default_company_id = self.company_ids[0]
        self.active_company_ids = None
        self.employees = employees if employees is not None else []
        self.tasks = tasks if tasks is not None else []
        self.activities = activities if activities is not None else []
        self.sales = sales if sales is not None else []
        self.crm = crm if crm is not None else []
        self.denied_models = set(denied_models or [])
        self.fail_model = dict(fail_model or {})
        self.missing_fields = {k: set(v) for k, v in (missing_fields or {}).items()}
        self.visible_counts = dict(visible_counts or {})
        self.calls = []
        self._fields = {
            "hr.employee": {
                "id": {"type": "integer"}, "name": {"type": "char"}, "job_title": {"type": "char"},
                "department_id": {"type": "many2one"}, "work_email": {"type": "char"},
                "work_phone": {"type": "char"}, "parent_id": {"type": "many2one"},
                "user_id": {"type": "many2one"}, "company_id": {"type": "many2one"},
            },
            "project.task": {
                "id": {"type": "integer"}, "name": {"type": "char"}, "project_id": {"type": "many2one"},
                "stage_id": {"type": "many2one"}, "state": {"type": "selection"},
                "is_closed": {"type": "boolean"}, "date_deadline": {"type": "date"},
                "create_date": {"type": "datetime"}, "write_date": {"type": "datetime"},
                "user_ids": {"type": "many2many"}, "company_id": {"type": "many2one"},
            },
            "mail.activity": {
                "id": {"type": "integer"}, "res_model": {"type": "char"}, "res_name": {"type": "char"},
                "activity_type_id": {"type": "many2one"}, "summary": {"type": "char"},
                "date_deadline": {"type": "date"}, "state": {"type": "selection"},
                "create_date": {"type": "datetime"}, "user_id": {"type": "many2one"},
            },
            "sale.order": {
                "id": {"type": "integer"}, "name": {"type": "char"}, "partner_id": {"type": "many2one"},
                "date_order": {"type": "datetime"}, "state": {"type": "selection"},
                "user_id": {"type": "many2one"}, "company_id": {"type": "many2one"},
                "currency_id": {"type": "many2one"}, "amount_untaxed": {"type": "monetary"},
                "amount_tax": {"type": "monetary"}, "amount_total": {"type": "monetary"},
            },
            "crm.lead": {
                "id": {"type": "integer"}, "name": {"type": "char"}, "partner_id": {"type": "many2one"},
                "type": {"type": "selection"}, "active": {"type": "boolean"},
                "stage_id": {"type": "many2one"}, "user_id": {"type": "many2one"},
                "company_id": {"type": "many2one"}, "company_currency": {"type": "many2one"},
                "expected_revenue": {"type": "monetary"}, "probability": {"type": "float"},
                "date_deadline": {"type": "date"}, "create_date": {"type": "datetime"},
            },
            "crm.stage": {
                "id": {"type": "integer"}, "name": {"type": "char"}, "is_won": {"type": "boolean"},
            },
        }

    def selected_companies(self, requested):
        chosen = requested or [self.default_company_id]
        if not set(chosen).issubset(self.company_ids):
            raise HTTPException(403, "Công ty không thuộc phạm vi tài khoản Odoo.")
        self.active_company_ids = chosen
        return chosen

    def read_fields(self, model):
        if model in self.fail_model:
            raise self.fail_model[model]
        if model in self.denied_models:
            raise OdooAccessError(f"Access denied on {model}", error_code=OdooErrorCode.ACCESS_DENIED)
        fields = dict(self._fields.get(model, {}))
        for drop in self.missing_fields.get(model, set()):
            fields.pop(drop, None)
        return fields

    def _rows_for(self, model):
        return {
            "hr.employee": self.employees,
            "project.task": self.tasks,
            "mail.activity": self.activities,
            "sale.order": self.sales,
            "crm.lead": self.crm,
        }.get(model, [])

    def call(self, model, method, args=None, kwargs=None):
        args = args or []
        kwargs = kwargs or {}
        self.calls.append((model, method, args, kwargs))
        if model in self.fail_model:
            raise self.fail_model[model]
        if method == "check_access_rights":
            return model not in self.denied_models
        if model in self.denied_models:
            raise OdooAccessError(f"Access denied on {model}", error_code=OdooErrorCode.ACCESS_DENIED)
        rows = list(self._rows_for(model))
        domain = args[0] if args else []
        # Apply simple id > last_id filtering for keyset pagination in fetch_all
        for cond in domain:
            if isinstance(cond, tuple) and len(cond) == 3:
                f, op, val = cond
                if f == "id" and op == ">":
                    rows = [r for r in rows if r["id"] > val]
                elif f == "id" and op == "in":
                    rows = [r for r in rows if r["id"] in val]
                elif f == "id" and op == "=":
                    rows = [r for r in rows if r["id"] == val]
                elif f == "name" and op == "ilike":
                    rows = [r for r in rows if str(val).lower() in str(r.get("name", "")).lower()]
                elif f == "user_id" and op == "=":
                    rows = [r for r in rows if (r.get("user_id")[0] if isinstance(r.get("user_id"), list | tuple) else r.get("user_id")) == val]
        if method == "search_count":
            if model in self.visible_counts:
                return self.visible_counts[model]
            return len(rows)
        if method == "search_read":
            limit = kwargs.get("limit")
            return rows[:limit] if limit else rows
        raise NotImplementedError((model, method))


def _weekly_req(**overrides):
    data = {
        "report_type": "employee_weekly",
        "date_from": date(2026, 11, 23),
        "date_to": date(2026, 11, 29),
        "timezone": "Asia/Bangkok",
        "telegram_user_id": 100,
        "chat_id": 100,
        "telegram_binding_id": "bind-1",
    }
    data.update(overrides)
    return ReportRequest(**data)


def test_employee_weekly_unknown_employee_raises():
    ctx = FakeWeeklyContext(employees=[{"id": 1, "name": "Nguyễn Văn An", "user_id": [20, "An"]}])
    req = _weekly_req(employee_name="Trần Không Tồn Tại")
    with pytest.raises(ValueError, match="Không tìm thấy nhân viên"):
        generate(ctx, req, lambda _n: None)


def test_employee_weekly_ambiguous_employee_name_raises():
    ctx = FakeWeeklyContext(employees=[
        {"id": 1, "name": "Nguyễn Văn An", "user_id": [20, "An"]},
        {"id": 2, "name": "Nguyễn Thị Bình", "user_id": [21, "Bình"]},
    ])
    req = _weekly_req(employee_name="Nguyễn")
    with pytest.raises(ValueError, match="nhiều nhân viên"):
        generate(ctx, req, lambda _n: None)


def test_employee_weekly_employee_without_odoo_user_raises():
    ctx = FakeWeeklyContext(employees=[
        {"id": 3, "name": "Lê Chưa Gắn User", "user_id": False},
    ])
    req = _weekly_req(employee_name="Lê Chưa Gắn User")
    with pytest.raises(ValueError, match="chưa gắn tài khoản"):
        generate(ctx, req, lambda _n: None)


def test_employee_weekly_defaults_to_requester_only_when_unspecified():
    ctx = FakeWeeklyContext(employees=[
        {"id": 10, "name": "Requester User", "user_id": [10, "Requester User"]},
    ])
    req = _weekly_req()
    result = generate(ctx, req, lambda _n: None)
    profile = next(s for s in result["sections"] if s["type"] == "employee_profile")["summary"][0]
    assert profile["user_id"] == 10


def test_employee_weekly_timezone_period_and_open_tasks_snapshot():
    ctx = FakeWeeklyContext(
        employees=[{"id": 1, "name": "Nguyễn Văn An", "user_id": [20, "An"]}],
        tasks=[
            {"id": 101, "name": "Task xong trong tuần", "project_id": [1, "P1"], "stage_id": [2, "Done"],
             "state": "1_done", "is_closed": True, "date_deadline": "2026-11-25",
             "create_date": "2026-11-23 03:00:00", "write_date": "2026-11-25 04:00:00", "company_id": [1, "C1"]},
            {"id": 102, "name": "Task đang mở từ trước", "project_id": [1, "P1"], "stage_id": [1, "In Progress"],
             "state": "01_in_progress", "is_closed": False, "date_deadline": "2026-11-20",
             "create_date": "2026-11-01 03:00:00", "write_date": "2026-11-10 04:00:00", "company_id": [1, "C1"]},
        ],
        sales=[
            {"id": 201, "name": "SO001", "partner_id": [5, "KH A"], "date_order": "2026-11-23 05:00:00",
             "state": "sale", "amount_total": 1000, "company_id": [1, "C1"], "currency_id": [1, "VND"]},
        ],
        crm=[
            {"id": 301, "name": "Deal A", "partner_id": [5, "KH A"], "stage_id": [1, "New"],
             "expected_revenue": 500, "probability": 50, "company_id": [1, "C1"], "company_currency": [1, "VND"]},
        ],
    )
    req = _weekly_req(employee_name="Nguyễn Văn An")
    result = generate(ctx, req, lambda _n: None)

    # Verify sale.order and crm.lead used Asia/Bangkok -> UTC period_domain (2026-11-22 17:00:00 .. 2026-11-29 17:00:00)
    sale_domains = [args[0] for m, meth, args, _ in ctx.calls if m == "sale.order" and meth == "search_count"]
    assert any(("date_order", ">=", "2026-11-22 17:00:00") in d and ("date_order", "<", "2026-11-29 17:00:00") in d for d in sale_domains)
    crm_domains = [args[0] for m, meth, args, _ in ctx.calls if m == "crm.lead" and meth == "search_count"]
    assert any(("create_date", ">=", "2026-11-22 17:00:00") in d and ("create_date", "<", "2026-11-29 17:00:00") in d for d in crm_domains)

    # Verify open tasks are clearly separated and labeled as current snapshot
    task_sections = [s for s in result["sections"] if s["type"] == "tasks"]
    assert task_sections
    summary = task_sections[0]["summary"][0]
    assert "open_tasks_snapshot_count" in summary
    assert summary["open_tasks_snapshot_count"] == 1
    assert any("hiện trạng" in w.lower() or "hiện trạng" in task_sections[0].get("title", "").lower()
               or "hiện trạng" in chat_summary(result).lower() for w in result["warnings"] + [""])


def test_employee_weekly_permission_error_warns_but_network_and_lease_stop():
    # Optional section permission error -> warning, report still completes
    ctx_perm = FakeWeeklyContext(
        employees=[{"id": 1, "name": "An", "user_id": [20, "An"]}],
        denied_models={"crm.lead", "mail.activity"},
    )
    result = generate(ctx_perm, _weekly_req(employee_name="An"), lambda _n: None)
    assert any("crm" in w.lower() or "cơ hội" in w.lower() for w in result["warnings"])
    assert any("hoạt động" in w.lower() or "activity" in w.lower() for w in result["warnings"])

    # Optional section not installed on Odoo ("Object project.task doesn't exist") -> warning, report still completes
    ctx_missing_mod = FakeWeeklyContext(
        employees=[{"id": 1, "name": "An", "user_id": [20, "An"]}],
        fail_model={"project.task": OdooError("Odoo RPC Fault: 2 Object project.task doesn't exist")},
    )
    res_mod = generate(ctx_missing_mod, _weekly_req(employee_name="An"), lambda _n: None)
    assert any("project.task" in w.lower() for w in res_mod["warnings"])

    # Network error mid-section -> MUST raise, never swallowed
    ctx_net = FakeWeeklyContext(
        employees=[{"id": 1, "name": "An", "user_id": [20, "An"]}],
        fail_model={"sale.order": OdooNetworkError("Connection timed out")},
    )
    with pytest.raises(OdooNetworkError):
        generate(ctx_net, _weekly_req(employee_name="An"), lambda _n: None)

    # Data inconsistency (ValueError) mid-section -> MUST raise, never swallowed
    ctx_inconsistent = FakeWeeklyContext(
        employees=[{"id": 1, "name": "An", "user_id": [20, "An"]}],
        fail_model={"crm.lead": ValueError("Dữ liệu thay đổi trong lúc đọc")},
    )
    with pytest.raises(ValueError, match="Dữ liệu thay đổi"):
        generate(ctx_inconsistent, _weekly_req(employee_name="An"), lambda _n: None)

    # LeaseLost from checkpoint -> MUST raise, never swallowed
    ctx_lease = FakeWeeklyContext(
        employees=[{"id": 1, "name": "An", "user_id": [20, "An"]}],
        tasks=[{"id": 1, "name": "T1", "company_id": [1, "C1"]}],
    )
    def lose_lease(_n):
        raise LeaseLost()
    with pytest.raises(LeaseLost):
        generate(ctx_lease, _weekly_req(employee_name="An"), lose_lease)


def test_employee_weekly_groups_totals_by_company_and_currency():
    ctx = FakeWeeklyContext(
        employees=[{"id": 1, "name": "An", "user_id": [20, "An"]}],
        sales=[
            {"id": 1, "name": "SO1", "partner_id": [1, "A"], "date_order": "2026-11-24 05:00:00",
             "state": "sale", "amount_total": 1000000, "company_id": [1, "Công ty A"], "currency_id": [1, "VND"], "user_id": [20, "An"]},
            {"id": 2, "name": "SO2", "partner_id": [2, "B"], "date_order": "2026-11-25 05:00:00",
             "state": "sale", "amount_total": 200, "company_id": [2, "Công ty B"], "currency_id": [2, "USD"], "user_id": [20, "An"]},
            {"id": 3, "name": "SO3", "partner_id": [2, "B"], "date_order": "2026-11-26 05:00:00",
             "state": "draft", "amount_total": 50, "company_id": [2, "Công ty B"], "currency_id": [2, "USD"], "user_id": [20, "An"]},
        ],
        crm=[
            {"id": 11, "name": "Lead 1", "partner_id": [1, "A"], "stage_id": [1, "New"],
             "expected_revenue": 5000000, "probability": 40, "company_id": [1, "Công ty A"], "company_currency": [1, "VND"], "user_id": [20, "An"]},
            {"id": 12, "name": "Lead 2", "partner_id": [2, "B"], "stage_id": [1, "New"],
             "expected_revenue": 300, "probability": 60, "company_id": [2, "Công ty B"], "company_currency": [2, "USD"], "user_id": [20, "An"]},
        ],
        company_ids=[1, 2],
    )
    req = _weekly_req(employee_name="An", company_ids=[1, 2])
    result = generate(ctx, req, lambda _n: None)

    sales_sec = next(s for s in result["sections"] if s["type"] == "sales")
    sale_groups = [item for item in sales_sec["summary"] if item.get("company") and item.get("currency")]
    assert len(sale_groups) == 2
    by_key = {(g["company"], g["currency"]): g for g in sale_groups}
    assert Decimal(str(by_key[("Công ty A", "VND")]["confirmed_value"])) == Decimal("1000000")
    assert Decimal(str(by_key[("Công ty B", "USD")]["confirmed_value"])) == Decimal("200")
    assert Decimal(str(by_key[("Công ty B", "USD")]["quotes_value"])) == Decimal("50")

    crm_sec = next(s for s in result["sections"] if s["type"] == "crm")
    crm_groups = [item for item in crm_sec["summary"] if item.get("company") and item.get("currency")]
    assert len(crm_groups) == 2
    crm_by_key = {(g["company"], g["currency"]): g for g in crm_groups}
    assert Decimal(str(crm_by_key[("Công ty A", "VND")]["expected_revenue"])) == Decimal("5000000")
    assert Decimal(str(crm_by_key[("Công ty B", "USD")]["expected_revenue"])) == Decimal("300")

    summary_text = chat_summary(result)
    assert "Công ty A" in summary_text and "VND" in summary_text
    assert "Công ty B" in summary_text and "USD" in summary_text
    assert export_docx(result)
    assert export_xlsx(result)


def test_employee_weekly_validate_result_access_checks_all_sections_and_revocation():
    ctx = FakeWeeklyContext(
        employees=[{"id": 1, "name": "An", "user_id": [20, "An"], "company_id": [1, "C1"]}],
        tasks=[{"id": 101, "name": "Task 1", "project_id": [1, "P1"], "stage_id": [1, "Open"],
                "state": "01_in_progress", "is_closed": False, "date_deadline": "2026-11-28",
                "create_date": "2026-11-24 03:00:00", "write_date": "2026-11-24 03:00:00", "company_id": [1, "C1"]}],
        activities=[{"id": 401, "res_model": "project.task", "res_name": "Task 1",
                     "activity_type_id": [1, "Call"], "summary": "Call client",
                     "date_deadline": "2026-11-25", "state": "today", "create_date": "2026-11-24 02:00:00",
                     "user_id": [20, "An"]}],
        sales=[{"id": 201, "name": "SO1", "partner_id": [1, "A"], "date_order": "2026-11-24 05:00:00",
                "state": "sale", "amount_total": 1000, "company_id": [1, "C1"], "currency_id": [1, "VND"], "user_id": [20, "An"]}],
        crm=[{"id": 301, "name": "Lead 1", "partner_id": [1, "A"], "stage_id": [1, "New"],
              "expected_revenue": 500, "probability": 50, "company_id": [1, "C1"], "company_currency": [1, "VND"], "user_id": [20, "An"]}],
    )
    req = _weekly_req(employee_name="An")
    result = generate(ctx, req, lambda _n: None)
    params = req.model_dump(mode="json")

    # 1. Valid access passes without KeyError
    validate_result_access(ctx, params, result)

    # 2. Revoking read access on any included section (e.g. hr.employee, mail.activity, sale.order) -> 403
    for revoked_model in ("hr.employee", "project.task", "mail.activity", "sale.order", "crm.lead"):
        revoked_ctx = FakeWeeklyContext(
            employees=ctx.employees, tasks=ctx.tasks, activities=ctx.activities,
            sales=ctx.sales, crm=ctx.crm, denied_models={revoked_model},
        )
        with pytest.raises(HTTPException) as exc:
            validate_result_access(revoked_ctx, params, result)
        assert exc.value.status_code == 403

    # 3. Record visibility revoked (search_count mismatch) -> 403
    reduced_ctx = FakeWeeklyContext(
        employees=ctx.employees, tasks=ctx.tasks, activities=ctx.activities,
        sales=ctx.sales, crm=ctx.crm, visible_counts={"sale.order": 0},
    )
    with pytest.raises(HTTPException) as exc:
        validate_result_access(reduced_ctx, params, result)
    assert exc.value.status_code == 403

    # 4. Tampered/disallowed model in saved section -> 403
    tampered = {**result, "sections": [{"type": "employee_profile", "model": "ir.config_parameter", "rows": [{"id": 1}]}]}
    with pytest.raises(HTTPException) as exc:
        validate_result_access(ctx, params, tampered)
    assert exc.value.status_code == 403
