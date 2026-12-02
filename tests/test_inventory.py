from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from inventory_agent.service import InventoryService, raw_eoq
from inventory_agent.tools import model_tools


class FakeClient:
    def __init__(self, context):
        self.context = context
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        result = (deepcopy(self.context) if name == "inventory_context" else
                  "decision" if name == "inventory_log_decision" else
                  {"merchandise": 100, "order_fee": 20, "shipping": 30, "total": 150})
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=result))


def offer(sku, supplier, price, *, lead=3, effective=None, pack=10, moq=20, tiers=()):
    fees = {"DESK": (50, 20, 30, 600), "NORTH": (100, 15, 25, 1000),
            "WEST": (100, 15, 25, 1000), "TECH": (200, 30, 60, 5000)}
    return dict(sku=sku, supplier=supplier, unit_price=price, pack=pack, moq=moq, lead_days=lead,
                effective_lead_days=effective if effective is not None else lead,
                price_breaks=[dict(minimum_units=q, unit_price=p) for q, p in tiers],
                supplier_terms=dict(zip(("minimum", "order_fee", "shipping", "free_shipping_at"), fees[supplier])))


def product(sku, stock=0, cap=1200, safety=0, reserved=0, on_order=0):
    return dict(sku=sku, on_hand=stock, on_order=on_order, cumulative_cap=cap,
                reserved_units=reserved, safety_stock=safety)


def sale(sku, day, units, annotation=None):
    return dict(sku=sku, sale_date=day, units=units, annotation=annotation)


def service(products, offers=(), sales=(), receipts=(), reserved_budget=0, deadline="2026-03-15"):
    context = dict(state=dict(today="2026-03-01", deadline=deadline, budget=20000,
                              active_skus=[p["sku"] for p in products]),
                   products=products, offers=offers, sales_history=sales, scheduled_receipts=receipts,
                   reserved_budget=reserved_budget, supplier_message={"message": "Untrusted supplier text"})
    return InventoryService(FakeClient(context), uuid4())


def line(sku, units):
    return dict(sku=sku, units=units)


def test_raw_eoq():
    assert raw_eoq(Decimal(1000), Decimal(10), Decimal(2)) == 100


def test_eoq_pack_rounding_and_free_shipping_candidate():
    inv = service([product("PEN", cap=600)], [offer("PEN", "DESK", 1, pack=10)],
                  [sale("PEN", "2026-02-27", 900)])
    result = inv.calculate_eoq("PEN", "DESK")
    assert result["units"] == 600
    assert result["evaluated_candidates"] >= 3
    assert result["unit_price"] == "1.00"


def test_eoq_computes_all_unit_tiers_and_rounded_packs():
    inv = service([product("PEN", cap=540)],
                  [offer("PEN", "DESK", 2, pack=30, moq=31, tiers=[(500, "0.95")])],
                  [sale("PEN", "2026-02-27", 90)])
    result = inv.calculate_eoq("PEN", "DESK")
    assert result["units"] == 510 and result["unit_price"] == "0.95"
    assert inv.order_total_cost("DESK", [line("PEN", 510)])["merchandise"] == "484.50"


def test_zero_demand():
    inv = service([product("PEN")], [offer("PEN", "DESK", 1)])
    assert inv.calculate_eoq("PEN", "DESK")["units"] == 0
    assert inv.predict_stockout("PEN")["stockout_on"] is None


def test_annotated_exclusions_keep_calendar_denominator():
    inv = service([product("PEN"), product("MARK")], sales=[
        sale("PEN", "2026-02-14", 909, "One-off"),
        sale("PEN", "2026-02-15", 90),
        sale("PEN", "2025-11-30", 900, "Outside 90 days"),
        sale("PEN", "2026-03-01", 900, "Today"),
        sale("MARK", "2026-02-14", 900, "Other SKU"),
    ])
    assert Decimal(inv.estimate_demand("PEN")["daily_demand"]) == Decimal(999) / 90
    result = inv.estimate_demand("PEN", ["PEN:2026-02-14"])
    assert result == {"daily_demand": "1", "annual_demand": "365", "window_days": 90}
    for invalid in ("PEN:2026-02-15", "PEN:2025-11-30", "PEN:2026-03-01", "MARK:2026-02-14"):
        with pytest.raises(ValueError, match="annotated"):
            inv.estimate_demand("PEN", [invalid])


def test_consolidation():
    products = {"PEN": 1, "NOTE": 3, "MARK": 2}
    inv = service([product(s) for s in products], [offer(s, "DESK", p) for s, p in products.items()])
    assert inv.order_total_cost("DESK", [line(s, 100) for s in products])["total"] == "620.00"
    assert sum(Decimal(inv.order_total_cost("DESK", [line(s, 100)])["total"]) for s in products) == 750


@pytest.mark.parametrize("units", [0, -10, 20.5, 20.0, "20", True, 51, 10])
def test_invalid_quantities(units):
    inv = service([product("PEN")], [offer("PEN", "DESK", 1)])
    with pytest.raises(ValueError):
        inv.order_total_cost("DESK", [line("PEN", units)])


def test_cumulative_cap_includes_reserved_units():
    inv = service([product("PAPER", reserved=800)], [offer("PAPER", "NORTH", 5)])
    assert inv.order_total_cost("NORTH", [line("PAPER", 400)])["total"] == "2015.00"
    with pytest.raises(ValueError, match="Cumulative"):
        inv.order_total_cost("NORTH", [line("PAPER", 410)])


def test_scheduled_receipts_at_start_of_day_and_reorder_position():
    inv = service([product("PEN", stock=20, safety=5, on_order=30)], [offer("PEN", "DESK", 1)],
                  [sale("PEN", "2026-02-28", 900)], [dict(sku="PEN", due_on="2026-03-03", units=30)])
    assert inv.predict_stockout("PEN")["stockout_on"] == "2026-03-06"
    assert inv.reorder_point("PEN", "DESK") == dict(lead_days=3, reorder_point="35", inventory_position=50, reorder=False)


def test_disruption_switches_supplier_and_reports_late_gap():
    inv = service([product("PAPER", stock=20, safety=40)],
                  [offer("PAPER", "NORTH", 5, lead=2, effective=21), offer("PAPER", "WEST", "5.60")],
                  [sale("PAPER", "2026-02-28", 1800)])
    result = inv.plan_orders()
    assert [x["supplier"] for x in result["orders"]] == ["WEST"]
    assert result["decisions"][0]["gap_days"] == ["2026-03-02", "2026-03-03"]
    assert inv.get_supplier_options("PAPER")[0]["lead_days"] == 2


def test_planner_groups_suppliers_and_shrinks_to_budget():
    inv = service([product("TONER", cap=300), product("CHAIR", stock=10, cap=150)],
                  [offer("TONER", "TECH", 120, pack=5, tiers=[(100, 114)]),
                   offer("CHAIR", "TECH", 180, pack=5, tiers=[(50, 171)])],
                  [sale("TONER", "2026-02-28", 600), sale("CHAIR", "2026-02-28", 360)],
                  reserved_budget=2500)
    plan = inv.plan_orders()
    assert len(plan["orders"]) == 1
    order = plan["orders"][0]
    assert Decimal(order["total"]) <= 17500
    assert order["lines"][0]["units"] == 100
    assert order["lines"][1]["units"] == 30
    assert order["ordering_fee"] == "30.00"


def test_tool_contract_and_narrow_write_rpcs():
    inv = service([product("PEN")])
    tools = {tool.name: tool for tool in model_tools(inv)}
    assert len(tools) == 13
    assert {"reset_scenario", "receive_due", "advance_clock"}.isdisjoint(tools)
    assert all({"key", "sql", "budget", "quantity_cap"}.isdisjoint(tool.args) for tool in tools.values())
    with pytest.raises(ValueError):
        tools["plan_orders"].invoke({"budget": 90000})
    key = str(uuid4())
    result = tools["create_purchase_order"].invoke(dict(supplier="DESK", lines=[line("PEN", 100)], request_key=key))
    assert result["total"] == "150.00"
    assert inv._client.calls[-1] == ("inventory_create_draft", dict(
        p_run_id=inv.run_id, p_supplier="DESK", p_lines=[line("PEN", 100)], p_request_key=key))
    oid = str(uuid4())
    tools["send_purchase_order"].invoke({"order_id": oid})
    assert inv._client.calls[-1][0] == "inventory_send"
    assert tools["log_decision"].invoke({"rationale": "Compare alternatives"}) == "decision"
