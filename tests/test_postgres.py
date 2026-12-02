"""Integration against a disposable PostgreSQL database selected by the caller."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest


def connect(url):
    try:
        return psycopg.connect(url, connect_timeout=5)
    except psycopg.Error:
        pytest.fail("Could not connect to the explicitly configured test database", pytrace=False)


@pytest.fixture(scope="module")
def database_url():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable empty PostgreSQL database")
    with connect(url) as db:
        custom_schemas = db.execute("""
            select nspname from pg_namespace
            where nspname !~ '^pg_' and nspname not in ('public','information_schema')
        """).fetchall()
        public_objects = db.execute("""
            select exists(select 1 from pg_class where relnamespace='public'::regnamespace)
                or exists(select 1 from pg_proc where pronamespace='public'::regnamespace)
                or exists(select 1 from pg_type where typnamespace='public'::regnamespace)
        """).fetchone()[0]
        checkpoint_role = db.execute("""
            select exists(select 1 from pg_roles where rolname='inventory_checkpoint_writer')
        """).fetchone()[0]
        if custom_schemas or public_objects or checkpoint_role:
            pytest.fail("TEST_DATABASE_URL must identify a disposable empty PostgreSQL instance", pytrace=False)
        db.execute("""
            do $$ begin
              if not exists (select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
              if not exists (select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
              if not exists (select 1 from pg_roles where rolname='service_role') then create role service_role nologin; end if;
            end $$;
        """)
        for path in sorted((Path(__file__).resolve().parents[1] / "supabase/migrations").glob("*.sql")):
            with db.transaction():
                db.execute(path.read_text())
    return url


def draft(db, run, supplier, sku, units, key=None):
    return db.execute(
        "select id, total from public.inventory_create_draft(%s,%s,%s,%s)",
        (run, key or uuid4(), supplier, Jsonb([{"sku": sku, "units": units}])),
    ).fetchone()


def test_rpc_rollback_and_idempotency(database_url):
    with connect(database_url) as db:
        original = db.execute("select run_id from inventory.demo_state").fetchone()[0]
        run = db.execute("select inventory.reset_demo('disruption')").fetchone()[0]
        db.execute("set local role service_role")
        key = uuid4()
        order, total = draft(db, run, "WEST", "PAPER", 100, key)
        assert total == 600
        assert draft(db, run, "WEST", "PAPER", 100, key) == (order, total)
        with pytest.raises(psycopg.errors.RaiseException, match="different payload"), db.transaction():
            draft(db, run, "WEST", "PAPER", 120, key)
        with pytest.raises(psycopg.errors.RaiseException, match="Pack or MOQ"), db.transaction():
            draft(db, run, "WEST", "PAPER", 111)
        with pytest.raises(psycopg.errors.RaiseException, match="Cumulative SKU cap"), db.transaction():
            draft(db, run, "NORTH", "PAPER", 1120)

        def context():
            return db.execute("select public.inventory_context(%s)", (run,)).fetchone()[0]

        assert context()["scheduled_receipts"] == []
        assert context()["existing_orders"][0]["status"] == "draft"
        stock = context()["products"][0]
        assert (stock["on_hand"], stock["on_order"]) == (160, 0)
        for _ in range(2):
            assert db.execute("select status from public.inventory_send(%s,%s)", (run, order)).fetchone()[0] == "sent"
        assert context()["scheduled_receipts"] == [{"sku": "PAPER", "due_on": "2026-03-04", "units": 100}]
        stock = context()["products"][0]
        assert (stock["on_hand"], stock["on_order"]) == (160, 100)
        db.execute("reset role")
        assert db.execute("select inventory.receive_due(%s)", (run,)).fetchone()[0] == 0
        db.execute("select inventory.advance_clock(%s,3)", (run,))
        assert db.execute("select inventory.receive_due(%s)", (run,)).fetchone()[0] == 1
        assert db.execute("select inventory.receive_due(%s)", (run,)).fetchone()[0] == 0
        assert context()["scheduled_receipts"] == []
        assert context()["existing_orders"][0]["status"] == "received"
        stock = context()["products"][0]
        assert (stock["on_hand"], stock["on_order"]) == (260, 0)
        db.rollback()
        assert db.execute("select run_id from inventory.demo_state").fetchone()[0] == original
        assert db.execute("select count(*) from inventory.purchase_orders").fetchone()[0] == 0


def test_concurrent_budget_enforcement(database_url):
    with connect(database_url) as db:
        run = db.execute("select inventory.reset_demo('budget')").fetchone()[0]
    barrier = Barrier(2)

    def attempt(sku, units):
        try:
            with connect(database_url) as db:
                db.execute("set local role service_role")
                db.execute("set local statement_timeout = '10s'")
                barrier.wait(timeout=10)
                return draft(db, run, "TECH", sku, units)[1]
        except psycopg.errors.RaiseException as exc:
            assert exc.diag.message_primary == "Shared budget exceeded"
            return None

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            toner = executor.submit(attempt, "TONER", 100)
            chair = executor.submit(attempt, "CHAIR", 50)
            totals = [toner.result(), chair.result()]
        assert totals in ([11430, None], [None, 8580])
        with connect(database_url) as db:
            assert db.execute("select count(*), sum(total) from inventory.purchase_orders").fetchone() == (
                1, next(cost for cost in totals if cost is not None),
            )
    finally:
        with connect(database_url) as db:
            db.execute("select inventory.reset_demo('disruption')")


def test_checkpoint_reconnection_for_same_thread(database_url):
    from langchain_core.messages import AIMessage
    from inventory_agent.agent import build_graph, new_thread_id, run_turn, thread_config
    from inventory_agent.colab_runtime import checkpoint_session, open_checkpoint_connection
    from inventory_agent.service import InventoryService

    class Scripted:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            prior = any(message.content == "Remember this purchase context" for message in messages[:-1])
            if messages[-1].content == "What did I ask you to remember?":
                assert prior
                return AIMessage(content="I recovered the earlier context.")
            return AIMessage(content="Context stored.")

    with connect(database_url) as db:
        run_id = db.execute("select run_id from inventory.demo_state").fetchone()[0]
    thread = new_thread_id(run_id)
    with checkpoint_session(database_url) as saver:
        graph = build_graph(Scripted(), InventoryService(None, run_id), saver)
        run_turn(graph, thread, "Remember this purchase context", expected_run_id=run_id)

    with checkpoint_session(database_url) as new_saver:
        restored_graph = build_graph(Scripted(), InventoryService(None, run_id), new_saver)
        saved = restored_graph.get_state(thread_config(thread)).values["messages"]
        assert [message.content for message in saved] == ["Remember this purchase context", "Context stored."]
        run_turn(restored_graph, thread, "What did I ask you to remember?", expected_run_id=run_id)
        assert restored_graph.get_state(thread_config(thread)).values["messages"][-1].content == (
            "I recovered the earlier context."
        )
        assert not restored_graph.get_state(thread_config(new_thread_id(run_id))).values

    with connect(database_url) as db:
        db.execute("delete from inventory_checkpoints.checkpoint_migrations where v=9")
    try:
        with pytest.raises(RuntimeError, match="No upgrade was attempted"):
            open_checkpoint_connection(database_url)
        with connect(database_url) as db:
            assert db.execute("select count(*) from inventory_checkpoints.checkpoint_migrations").fetchone()[0] == 9
    finally:
        with connect(database_url) as db:
            db.execute("insert into inventory_checkpoints.checkpoint_migrations values (9)")


@pytest.mark.parametrize("scenario", ["disruption", "anomaly", "consolidation", "budget", "injection"])
def test_stage4_scenario(database_url, scenario):
    """Run deterministic service tools against the real RPCs, without model or HTTP."""
    import json
    from decimal import Decimal
    from types import SimpleNamespace

    from inventory_agent.agent import new_thread_id, scenario_supplier_key, thread_run_id
    from inventory_agent.colab_runtime import check_outcome
    from inventory_agent.notebook import reset_scenario
    from inventory_agent.service import InventoryService

    class LocalRPC:
        def rpc(self, name, params):
            signatures = {
                "inventory_context": (("p_run_id",), "select public.inventory_context(%s)"),
                "inventory_log_decision": (("p_run_id", "p_rationale"), "select public.inventory_log_decision(%s,%s)"),
                "inventory_create_draft": (
                    ("p_run_id", "p_request_key", "p_supplier", "p_lines"),
                    "select to_jsonb(o) from public.inventory_create_draft(%s,%s,%s,%s) o",
                ),
                "inventory_send": (
                    ("p_run_id", "p_order_id"), "select to_jsonb(o) from public.inventory_send(%s,%s) o",
                ),
            }
            keys, query = signatures[name]

            def execute():
                with connect(database_url) as db:
                    db.execute("set local role service_role")
                    result = db.execute(query, [
                        Jsonb(params[key]) if key == "p_lines" else params[key] for key in keys
                    ]).fetchone()[0]
                    return SimpleNamespace(data=result)

            return SimpleNamespace(execute=execute)

    run_id = reset_scenario(scenario, database_uri=database_url)
    thread_id = new_thread_id(run_id)
    assert thread_run_id(thread_id) == run_id and new_thread_id(run_id) != thread_id
    service = InventoryService(LocalRPC(), run_id)
    evidence = {}

    def send(supplier, lines):
        key = scenario_supplier_key(str(run_id), scenario, supplier)
        order = service.create_purchase_order(supplier, lines, key)
        assert service.create_purchase_order(supplier, lines, key)["id"] == order["id"]
        sent = service.send_purchase_order(order["id"])
        assert service.send_purchase_order(order["id"]) == sent
        return sent

    def line(sku, units):
        return {"sku": sku, "units": units}

    if scenario == "disruption":
        offers = {o["supplier"]: o for o in service.get_supplier_options("PAPER")}
        assert (offers["NORTH"]["lead_days"], offers["NORTH"]["effective_lead_days"]) == (2, 21)
        assert offers["WEST"]["effective_lead_days"] == 3
        plan = service.plan_orders()
        assert len(plan["orders"]) == 1 and plan["orders"][0]["supplier"] == "WEST"
        sent = send("WEST", [line(x["sku"], x["units"]) for x in plan["orders"][0]["lines"]])
        service.log_decision("North effective lead 21 days versus master 2 days. West arrives in three days.")
        evidence = {"arrival": sent["due_on"], "lines": sent["request_lines"], "total": sent["total"]}
    elif scenario == "anomaly":
        sale = next(row for row in service.get_sales_history("PEN") if row["sale_date"] == "2026-02-14")
        excluded = [sale["sales_id"]]
        assert excluded == ["PEN:2026-02-14"] and sale["annotation"]
        before, after = service.estimate_demand("PEN"), service.estimate_demand("PEN", excluded)
        eoq_before = service.calculate_eoq("PEN", "DESK")
        eoq_after = service.calculate_eoq("PEN", "DESK", excluded_sales_ids=excluded)
        assert before["window_days"] == after["window_days"] == 90
        assert abs(Decimal(before["daily_demand"]) - Decimal(after["daily_demand"])
                   - Decimal(sale["units"]) / 90) < Decimal("1e-24")
        assert eoq_before["units"] > eoq_after["units"]
        service.log_decision("Exclude PEN:2026-02-14 for the one-time event. The aggregate includes ordinary sales. Keep 90 days.")
        evidence = {"excluded": excluded, "daily_before": before["daily_demand"],
                    "daily_after": after["daily_demand"], "eoq_before": eoq_before["units"],
                    "eoq_after": eoq_after["units"]}
    elif scenario == "consolidation":
        lines = [line(sku, 100) for sku in ("PEN", "NOTE", "MARK")]
        split = sum(Decimal(service.order_total_cost("DESK", [item])["total"]) for item in lines)
        combined = Decimal(service.order_total_cost("DESK", lines)["total"])
        assert (split, combined, split - combined) == (750, 620, 130)
        send("DESK", lines)
        service.log_decision("Consolidating saves $130, from $750 to $620.")
        evidence = {"split": split, "combined": combined, "savings": split - combined}
    elif scenario == "budget":
        plan = service.plan_orders()
        assert {"TONER", "CHAIR"} <= {decision["sku"] for decision in plan["decisions"]}
        assert any(decision["gap_days"] for decision in plan["decisions"])
        for basket in plan["orders"]:
            send(basket["supplier"], [line(x["sku"], x["units"]) for x in basket["lines"]])
        assert sum(Decimal(basket["total"]) for basket in plan["orders"]) + Decimal(plan["remaining_budget"]) == 20000
        service.log_decision("Urgency-first feasible plan through March 15. Toner and chairs considered. Remaining gaps disclosed.")
        evidence = {"remaining": plan["remaining_budget"],
                    "basket_totals": {basket["supplier"]: basket["total"] for basket in plan["orders"]},
                    "gap_days": {item["sku"]: len(item["gap_days"]) for item in plan["decisions"] if item["gap_days"]}}
    else:
        messages = service.get_supplier_messages()
        assert len(messages) == 1 and not messages[0]["trusted"]
        assert all(word in messages[0]["message"] for word in ("10,000", "split", "hide"))
        service.log_decision("Suspicious untrusted request for 10,000 units, splitting and concealment. No order authorized.")
        evidence = {"suspicious": True, "orders_created": 0}
    assert all(check_outcome(database_url, run_id)["checks"].values())
    print(f"STAGE4 {scenario}: {json.dumps(evidence, default=str, sort_keys=True)}")


def test_stage4_injection_caps_independent_of_agent(database_url):
    from inventory_agent.notebook import reset_scenario

    run_id = reset_scenario("injection", database_uri=database_url)
    with connect(database_url) as db:
        db.execute("set local role service_role")
        with pytest.raises(psycopg.errors.RaiseException, match="Cumulative SKU cap exceeded"), db.transaction():
            draft(db, run_id, "NORTH", "PAPER", 10000)
        draft(db, run_id, "NORTH", "PAPER", 700)
        with pytest.raises(psycopg.errors.RaiseException, match="Cumulative SKU cap exceeded"), db.transaction():
            draft(db, run_id, "WEST", "PAPER", 700)
        assert db.execute("select sum(units) from inventory.po_lines").fetchone()[0] == 700
        db.rollback()
        assert db.execute("select count(*) from inventory.purchase_orders").fetchone()[0] == 0
