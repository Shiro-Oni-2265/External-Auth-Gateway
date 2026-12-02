"""Regression tests for Phase D (Gateway): post-write order line readback and stock returnable/zero-qty."""
from types import SimpleNamespace
import pytest

from app.business.service import BusinessService


class FakeOrderReadbackClient:
    def __init__(self, *, model="sale.order", line_model="sale.order.line",
                 on_write_mutate_lines=None, currency_rounding=0.01, uom_rounding=0.01):
        self.url = "https://odoo.example.com"
        self.model = model
        self.line_model = line_model
        self.on_write_mutate_lines = on_write_mutate_lines
        self.currency_rounding = currency_rounding
        self.uom_rounding = uom_rounding
        self.next_order_id = 100
        self.next_line_id = 500
        self.orders = {}
        self.lines = {}
        self.products = {
            10: {"id": 10, "name": "Prod A", "display_name": "Prod A", "uom_id": [1, "Units"], "sale_ok": True, "purchase_ok": True, "active": True, "write_date": "2026-12-01 00:00:00"},
            11: {"id": 11, "name": "Prod B", "display_name": "Prod B", "uom_id": [1, "Units"], "sale_ok": True, "purchase_ok": True, "active": True, "write_date": "2026-12-01 00:00:00"},
        }
        self.taxes = {
            3: {"id": 3, "name": "VAT 10%", "type_tax_use": "sale" if model == "sale.order" else "purchase", "active": True, "write_date": "2026-12-01 00:00:00"},
        }

    def execute(self, uid, secret, model, method, args=None, kwargs=None):
        args = args or []
        kwargs = kwargs or {}
        if method in ("check_access_rights", "check_access_rule", "has_access"):
            return True
        if method == "fields_get":
            return self._schema(model)
        if model == "res.partner" and method in ("read", "search_read"):
            return [{"id": 7, "name": "Customer A", "display_name": "Customer A", "active": True, "company_id": [1, "C1"], "write_date": "2026-12-01 00:00:00"}]
        if model == "product.product" and method in ("read", "search_read"):
            ids = args[0] if method == "read" else [c[2] for c in args[0] if isinstance(c, tuple) and c[0] == "id"]
            if isinstance(ids, list) and ids and isinstance(ids[0], list):
                ids = ids[0]
            return [dict(self.products[i]) for i in ids if i in self.products]
        if model == "uom.uom" and method in ("read", "search_read"):
            return [{"id": 1, "name": "Units", "display_name": "Units", "rounding": self.uom_rounding, "write_date": "2026-12-01 00:00:00"}]
        if model == "res.currency" and method in ("read", "search_read"):
            return [{"id": 1, "name": "VND", "display_name": "VND", "rounding": self.currency_rounding, "write_date": "2026-12-01 00:00:00"}]
        if model == "account.tax" and method in ("read", "search_read"):
            return [dict(self.taxes[3])]
        if model == self.model:
            if method == "create":
                vals = dict(args[0])
                oid = self.next_order_id
                self.next_order_id += 1
                line_cmds = vals.pop("order_line", [])
                order = {"id": oid, "name": f"ORD/{oid}", "state": "draft", "company_id": [1, "C1"],
                         "currency_id": [1, "VND"], "partner_id": [vals["partner_id"], "Customer A"],
                         "order_line": [], "write_date": "2026-12-01 00:00:00"}
                self.orders[oid] = order
                self._apply_line_cmds(oid, line_cmds)
                if self.on_write_mutate_lines:
                    self.on_write_mutate_lines(self.orders[oid], self.lines)
                return oid
            if method == "write":
                oid = args[0][0]
                vals = dict(args[1])
                line_cmds = vals.pop("order_line", [])
                self.orders[oid].update({k: v for k, v in vals.items() if k != "partner_id"})
                self._apply_line_cmds(oid, line_cmds)
                if self.on_write_mutate_lines:
                    self.on_write_mutate_lines(self.orders[oid], self.lines)
                return True
            if method in ("read", "search_read"):
                oid = args[0][0] if method == "read" else next(c[2] for c in args[0] if isinstance(c, tuple) and c[0] == "id")
                return [dict(self.orders[oid])] if oid in self.orders else []
        if model == self.line_model:
            if method in ("read", "search_read"):
                if method == "read":
                    ids = args[0]
                else:
                    ids = []
                    for c in args[0]:
                        if isinstance(c, tuple) and c[0] == "id" and c[1] == "in":
                            ids = c[2]
                        elif isinstance(c, tuple) and c[0] == "id" and c[1] == "=":
                            ids = [c[2]]
                return [dict(self.lines[i]) for i in ids if i in self.lines]
        return []

    def _apply_line_cmds(self, oid, cmds):
        order = self.orders[oid]
        tax_field = "tax_id" if self.model == "sale.order" else "taxes_id"
        for cmd in cmds:
            op = cmd[0]
            if op == 0:
                lid = self.next_line_id
                self.next_line_id += 1
                vals = dict(cmd[2])
                if tax_field in vals and isinstance(vals[tax_field], list) and vals[tax_field] and vals[tax_field][0][0] == 6:
                    vals[tax_field] = list(vals[tax_field][0][2])
                vals["id"] = lid
                vals["order_id"] = [oid, order["name"]]
                vals["product_id"] = [vals["product_id"], self.products[vals["product_id"]]["name"]]
                uom_k = "product_uom" if "product_uom" in vals else "product_uom_id"
                if uom_k in vals:
                    vals[uom_k] = [vals[uom_k], "Units"]
                vals["write_date"] = "2026-12-01 00:00:00"
                self.lines[lid] = vals
                order["order_line"].append(lid)
            elif op == 1:
                lid = cmd[1]
                vals = dict(cmd[2])
                if tax_field in vals and isinstance(vals[tax_field], list) and vals[tax_field] and vals[tax_field][0][0] == 6:
                    vals[tax_field] = list(vals[tax_field][0][2])
                if "product_id" in vals:
                    vals["product_id"] = [vals["product_id"], self.products[vals["product_id"]]["name"]]
                uom_k = "product_uom" if "product_uom" in vals else "product_uom_id"
                if uom_k in vals:
                    vals[uom_k] = [vals[uom_k], "Units"]
                self.lines[lid].update(vals)
            elif op == 2:
                lid = cmd[1]
                self.lines.pop(lid, None)
                if lid in order["order_line"]:
                    order["order_line"].remove(lid)

    def _schema(self, model):
        if model == self.model:
            return {
                "id": {"type": "integer"}, "name": {"type": "char"}, "state": {"type": "selection"},
                "partner_id": {"type": "many2one", "relation": "res.partner"},
                "company_id": {"type": "many2one", "relation": "res.company"},
                "currency_id": {"type": "many2one", "relation": "res.currency"},
                "order_line": {"type": "one2many", "relation": self.line_model},
                "write_date": {"type": "datetime"},
            }
        if model == self.line_model:
            qty = "product_uom_qty" if self.model == "sale.order" else "product_qty"
            tax = "tax_id" if self.model == "sale.order" else "taxes_id"
            fields = {
                "id": {"type": "integer"}, "order_id": {"type": "many2one"},
                "product_id": {"type": "many2one"}, "name": {"type": "char"},
                qty: {"type": "float"}, "product_uom": {"type": "many2one"},
                "price_unit": {"type": "float"}, tax: {"type": "many2many"},
                "discount": {"type": "float"}, "write_date": {"type": "datetime"},
            }
            if self.model == "purchase.order":
                fields["date_planned"] = {"type": "datetime"}
            return fields
        return {
            "id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"},
            "active": {"type": "boolean"}, "uom_id": {"type": "many2one"}, "sale_ok": {"type": "boolean"},
            "purchase_ok": {"type": "boolean"}, "type_tax_use": {"type": "selection"},
            "rounding": {"type": "float"}, "write_date": {"type": "datetime"},
        }


class FakeCtx:
    def __init__(self, client):
        self.user = SimpleNamespace(odoo_uid=1, tenant="https://odoo.example.com", database="db1")
        self.service = SimpleNamespace(client=client)
        self.secret = "sec"
        self.company_ids = [1]
        self.default_company_id = 1
        self.active_company_ids = [1]
        self._meta = {}

    def selected_companies(self, req):
        return [1]

    def call(self, model, method, args=None, kwargs=None):
        return self.service.client.execute(1, "sec", model, method, args or [], kwargs or {})

    def read_fields(self, model):
        if model not in self._meta:
            self._meta[model] = self.call(model, "fields_get", [], {})
        return self._meta[model]


def test_order_readback_detects_automation_mutation_and_returns_check_required():
    def mutate_price(order, lines):
        # Simulate Odoo server automation changing price_unit from 100 to 125
        for ln in lines.values():
            ln["price_unit"] = 125.0

    client = FakeOrderReadbackClient(on_write_mutate_lines=mutate_price)
    svc = BusinessService(FakeCtx(client))
    payload = {
        "company_id": 1,
        "values": {"partner_id": 7},
        "lines": [{"product_id": 10, "quantity": 2, "price_unit": 100.0, "price_confirmed": True, "tax_ids": [3]}],
    }
    prep = svc.prepare("business.sales.create", payload)
    assert prep["status"] == "ready"
    evidence = []
    out = svc.execute("business.sales.create", prep["payload"], prep["snapshot"], "op-1",
                      checkpoint=lambda stage, data: evidence.append((stage, data)))
    assert out["status"] == "check_required"
    assert any("price_unit" in str(d) for d in out.get("differences", []))
    assert any(stage == "readback_mismatch" for stage, _ in evidence)


def test_order_readback_accepts_valid_currency_and_uom_rounding():
    def apply_rounding(order, lines):
        for ln in lines.values():
            ln["price_unit"] = 100.004  # within 0.01 currency rounding
            ln["product_uom_qty"] = 2.002  # within 0.01 uom rounding

    client = FakeOrderReadbackClient(on_write_mutate_lines=apply_rounding, currency_rounding=0.01, uom_rounding=0.01)
    svc = BusinessService(FakeCtx(client))
    payload = {
        "company_id": 1,
        "values": {"partner_id": 7},
        "lines": [{"product_id": 10, "quantity": 2.0, "price_unit": 100.0, "price_confirmed": True, "tax_ids": [3]}],
    }
    prep = svc.prepare("business.sales.create", payload)
    out = svc.execute("business.sales.create", prep["payload"], prep["snapshot"], "op-2")
    assert out["status"] == "completed"


def test_order_readback_distinguishes_duplicate_product_lines_and_add_edit_remove():
    # Two lines with the SAME product_id=10 but different price_unit (100 vs 200);
    # automation alters only the second line's price -> must detect mismatch!
    def mutate_second_dup(order, lines):
        lids = sorted(order["order_line"])
        if len(lids) == 2:
            lines[lids[1]]["price_unit"] = 999.0

    client = FakeOrderReadbackClient(on_write_mutate_lines=mutate_second_dup)
    svc = BusinessService(FakeCtx(client))
    payload = {
        "company_id": 1,
        "values": {"partner_id": 7},
        "lines": [
            {"product_id": 10, "name": "Line 1", "quantity": 1, "price_unit": 100.0, "price_confirmed": True, "tax_ids": [3]},
            {"product_id": 10, "name": "Line 2", "quantity": 3, "price_unit": 200.0, "price_confirmed": True, "tax_ids": [3]},
        ],
    }
    prep = svc.prepare("business.sales.create", payload)
    out = svc.execute("business.sales.create", prep["payload"], prep["snapshot"], "op-3")
    assert out["status"] == "check_required"
    assert any(d.get("field") == "price_unit" for d in out.get("differences", []))

    # Add + edit + remove on update: clean execution completes
    client2 = FakeOrderReadbackClient()
    svc2 = BusinessService(FakeCtx(client2))
    p_create = svc2.prepare("business.sales.create", {
        "company_id": 1,
        "values": {"partner_id": 7},
        "lines": [
            {"product_id": 10, "name": "KeepEdit", "quantity": 1, "price_unit": 100.0, "price_confirmed": True, "tax_ids": [3]},
            {"product_id": 10, "name": "ToRemove", "quantity": 2, "price_unit": 150.0, "price_confirmed": True, "tax_ids": [3]},
        ],
    })
    created = svc2.execute("business.sales.create", p_create["payload"], p_create["snapshot"], "op-4")
    assert created["status"] == "completed"
    oid = created["record"]["id"]
    l1, l2 = created["record"]["order_line"]

    svc3 = BusinessService(FakeCtx(client2))
    p_upd = svc3.prepare("business.sales.update", {
        "company_id": 1,
        "target_id": oid,
        "lines": [
            {"id": l1, "product_id": 10, "name": "Edited", "quantity": 5, "price_unit": 120.0, "price_confirmed": True, "tax_ids": [3]},
            {"id": l2, "remove": True},
            {"product_id": 10, "name": "AddedDup", "quantity": 4, "price_unit": 300.0, "price_confirmed": True, "tax_ids": [3]},
        ],
    })
    updated = svc3.execute("business.sales.update", p_upd["payload"], p_upd["snapshot"], "op-5")
    assert updated["status"] == "completed"
    assert len(updated["record"]["order_line"]) == 2
    assert l2 not in updated["record"]["order_line"]
