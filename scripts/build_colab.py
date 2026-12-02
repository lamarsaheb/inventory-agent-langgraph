"""Generate the checked-in, standalone Colab notebook from source."""
import argparse
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "inventory_agent_colab.ipynb"
MODULES = ("service", "tools", "notebook", "agent", "colab_runtime")


def inlined(module: str) -> str:
    path = ROOT / "inventory_agent" / f"{module}.py"
    source = path.read_text()
    lines = source.splitlines(keepends=True)
    # Earlier cells already define the relative imports.
    for node in reversed(ast.parse(source).body):
        if isinstance(node, ast.ImportFrom) and node.level:
            del lines[node.lineno - 1:node.end_lineno]
    return "".join(lines)


def build() -> dict:
    cells = []

    def add(kind: str, name: str, source: str) -> None:
        cell = {"cell_type": kind, "id": name, "metadata": {}, "source": source.strip().splitlines(keepends=True)}
        if kind == "code":
            ast.parse(source, filename=f"{name}.py")
            cell.update(execution_count=None, outputs=[])
        cells.append(cell)

    add("markdown", "intro", """# Inventory agent · Stage 3

Run the setup, application, and preflight cells in order. The application code below
is generated from the repository sources and runs entirely inside this notebook.
Use your own inventory project and grant this notebook access to all five Colab
Secrets named in preflight. The preflight makes a small live OpenAI request.

Use the Supabase **Session pooler** connection string from **Connect**, on port
5432 with `sslmode=require` or stricter. The trusted notebook login needs permission
to run the inventory operator functions and access the pre-migrated checkpoint tables.
Use the backend service-role key for the Data API. Keep secrets out of cell source,
messages, and outputs.
""")
    requirements = (ROOT / "requirements.txt").read_text().splitlines()
    add("code", "install", """import subprocess
import sys

if sys.version_info[:2] != (3, 12):
    raise RuntimeError("Select a Python 3.12 Colab runtime.")
""" + f"packages = {json.dumps(requirements, indent=4)}\n"
          'subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", *packages], check=True)\n')

    labels = {
        "service": "Deterministic calculations and Supabase inventory service",
        "tools": "Typed inventory tool definitions",
        "notebook": "Trusted operator utilities",
        "agent": "System instructions, graph, and visible tool trace",
        "colab_runtime": "Persistence, scenario prompts, and outcome checks",
    }
    for module in MODULES:
        add("markdown", f"{module}-heading", f"## {labels[module]}")
        add("code", module, inlined(module))

    add("markdown", "preflight-heading", """## Preflight and persistent session

Keep these connections open while running the graph. After a restart, rerun setup
and preflight, then use **Restore a thread** with your saved thread ID.
""")
    add("code", "preflight", """import httpx

for resource_name in ("checkpoint_connection", "supabase_http", "openai_http"):
    resource = globals().get(resource_name)
    if resource is not None:
        resource.close()
secrets = load_colab_secrets()
validate_supabase_settings(secrets["SUPABASE_URL"], secrets["SUPABASE_DB_URI"])
openai_http = httpx.Client(timeout=30)
supabase_http = httpx.Client(timeout=20)
checkpoint_connection = None
try:
    model = make_model(secrets["OPENAI_API_KEY"], secrets["OPENAI_MODEL"], http_client=openai_http)
    validate_model(model)
    supabase_options = ClientOptions(httpx_client=supabase_http, postgrest_client_timeout=20,
                                     postgrest_client_retry=False, auto_refresh_token=False, persist_session=False)
    client = create_client(secrets["SUPABASE_URL"], secrets["SUPABASE_KEY"], supabase_options)
    checkpoint_connection = open_checkpoint_connection(secrets["SUPABASE_DB_URI"])
    saver = PostgresSaver(checkpoint_connection)
    try:
        current_run = checkpoint_connection.execute(
            "select run_id from inventory.demo_state where singleton"
        ).fetchone()["run_id"]
        InventoryService(client, current_run)._context()
    except Exception:
        raise RuntimeError("Supabase preflight failed. Check the operator login and SUPABASE_KEY access.") from None
except Exception:
    openai_http.close()
    supabase_http.close()
    if checkpoint_connection is not None:
        checkpoint_connection.close()
    raise
print("Tool-calling, Supabase access, and checkpoint version checks passed.")
""")
    add("markdown", "reset-heading", """## Start a new scenario

Run one notebook per project at a time. Use this cell before each scenario.
It clears this demo's orders and decisions, so record outcomes before resetting.
A reset begins a new run and requires a new thread. Save the printed thread ID.
""")
    add("code", "reset-scenario", """scenario = "disruption"  # disruption, anomaly, consolidation, budget, injection
run_id = reset_scenario(scenario, database_uri=secrets["SUPABASE_DB_URI"])
thread_id = new_thread_id(run_id)
inventory = InventoryService(client, run_id)
print("Save thread ID:", thread_id)
""")
    add("markdown", "restore-heading", """## Restore a thread

Use this cell instead of reset when returning to a saved thread, including after
a runtime restart. A reset makes prior runs historical. Their checkpoints can
still be read, but only the current run can access the inventory RPCs.
""")
    add("code", "restore-thread", """saved_thread_id = ""  # Paste a previously printed thread ID here.
if saved_thread_id:
    thread_id = saved_thread_id
    run_id = thread_run_id(thread_id)
    inventory = InventoryService(client, run_id)
    view = build_graph(model, inventory, saver)
    snapshot = view.get_state(thread_config(thread_id))
    if not snapshot.values.get("messages"):
        print("No saved messages for this exact ID.")
    for message in snapshot.values.get("messages", []):
        if isinstance(message, HumanMessage):
            print("User", message.content)
        else:
            display_message(message)
    if snapshot.next:
        print("The last turn was incomplete. Check committed orders before repeating any action.")
""")
    add("markdown", "scenario-heading", """## Run the selected scenario

The five built-in prompts are in the scenario code above.
Disruption, Consolidation and Budget request simulated
replenishment. The other two run with order writes disabled.
""")
    add("code", "run-scenario", """context = active_inventory(inventory, thread_id)
scenario = context["state"]["scenario"]
allow_orders, scenario_prompt = SCENARIO_PROMPTS[scenario]
graph = build_graph(model, inventory, saver, allow_orders=allow_orders)
if graph.get_state(thread_config(thread_id)).values.get("messages"):
    raise RuntimeError("This thread already has a conversation. Use the follow-up cell.")
run_turn(graph, thread_id, scenario_prompt, expected_run_id=inventory.run_id)
""")
    add("markdown", "checks-heading", "## Check committed outcomes")
    add("code", "verify-outcomes", """outcome = check_outcome(secrets["SUPABASE_DB_URI"], run_id)
for criterion, passed in outcome["checks"].items():
    print(criterion, "PASS" if passed else "CHECK")
print(json.dumps({"orders": outcome["orders"], "decisions": outcome["decisions"]}, default=str, indent=2))
print("Review the tool trace for the scenario's calculation and evidence checks in the Stage 4 guide.")
""")
    add("markdown", "follow-up-heading", """## Follow up with the same thread

Keep the same thread ID. Select write mode only if your prompt explicitly requests
simulated replenishment. The default is analysis-only.
""")
    add("code", "follow-up", """follow_up = "Summarize the earlier evidence and any remaining delivery gaps. Do not place orders."
allow_follow_up_orders = False
active_inventory(inventory, thread_id)
graph = build_graph(model, inventory, saver, allow_orders=allow_follow_up_orders)
run_turn(graph, thread_id, follow_up, expected_run_id=inventory.run_id)
""")
    add("markdown", "clock-heading", "## Advance the simulation and receive due orders")
    add("code", "receive-due", """days_to_advance = 3
print("Simulation date", advance_clock(run_id, days_to_advance, database_uri=secrets["SUPABASE_DB_URI"]))
print("Orders received", receive_due(run_id, database_uri=secrets["SUPABASE_DB_URI"]))
""")
    add("markdown", "close-heading", "## Close connections")
    add("code", "close-connections", """for connection in (checkpoint_connection, supabase_http, openai_http):
    connection.close()
secrets.clear()
print("Connections closed. Save the thread ID to restore this conversation later.")
""")
    return {"cells": cells, "metadata": {
        "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
        "language_info": {"name": "python", "version": "3.12"},
        "colab": {"provenance": []},
    }, "nbformat": 4, "nbformat_minor": 5}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    generated = json.dumps(build(), indent=1, ensure_ascii=False) + "\n"
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text() != generated:
            raise SystemExit("Notebook is out of date. Run python scripts/build_colab.py.")
    else:
        OUTPUT.write_text(generated)
