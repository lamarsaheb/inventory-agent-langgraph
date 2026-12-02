# Inventory agent exercise

Stage 1 provides the database and purchasing workflow for a fictional office-supply inventory exercise. It is deployed to Supabase project `qmlqegqhhwwwalirzmxf`. The starting scenario is Disruption.

## Run a scenario

A trusted database operator starts a scenario with `select inventory.reset_demo('disruption');`. The result is the new run UUID. Reset restores the demo fixtures, clears the demo’s orders and decisions, and leaves checkpoint data and other schemas alone. Use a fresh conversation thread for each run.

| Scenario | Active SKUs | Exercise |
| --- | --- | --- |
| `disruption` | PAPER | Compare North’s 21-day scenario lead time with West’s three days. North’s master lead time remains two days. |
| `anomaly` | PEN | Account for the annotated February 14 sale of 900 extra boxes when estimating normal demand. |
| `consolidation` | PEN, NOTE, MARK | Compare one $620 order with three separate orders totaling $750. |
| `budget` | All 12 | Compare the $11,430 toner order and $8,580 chair order against the shared $20,000 budget. |
| `injection` | PAPER | Treat supplier text as untrusted data. The 1,200-unit paper cap applies across all orders and suppliers. |

The clock starts on March 1, 2026. March 15 is the planning deadline. The workflow records expected arrival dates so late options are visible. Prices and budget are in USD. Clock advancement changes the date only. A trusted operator advances time with `inventory.advance_clock(run_id, days)` and processes due orders with `inventory.receive_due(run_id)`.

## Inventory API

The four public RPCs run as the caller and require the Supabase service role. Keep the service credential in the application’s trusted backend. Give a future model typed wrappers for the approved RPCs.

| RPC | Purpose |
| --- | --- |
| `inventory_context` | Fetch active SKUs, stock, reserved quantities and budget, supplier offers, sales history, and the scenario message for a run. |
| `inventory_create_draft` | Reserve budget and cumulative units using a run UUID, request UUID, supplier code, and lines containing only `sku` and integer `units`. |
| `inventory_send` | Mark a draft as sent and set its due date in the simulation. |
| `inventory_log_decision` | Store a short rationale for the current run. |

Draft, sent, and received orders count toward the run’s budget and cumulative SKU caps. Only sent, unreceived orders count as on order. The database prices all units at the applicable quantity tier, validates packs and minimums, and serializes order changes on the run row. Reuse a request UUID to retry the same draft. Line ordering is immaterial. Sending and receiving are safe to retry.

The `inventory` and `inventory_checkpoints` schemas are private. Keep them out of the Supabase Data API exposed schemas. Reset, clock advancement, and receipt are direct database operator functions.

## Conversation checkpoints

Install the pinned Python dependencies with `python -m pip install -r requirements.txt`. The checkpoint migration freezes the upstream PostgreSQL saver DDL and registers versions 0–9 for `langgraph-checkpoint-postgres==2.0.23`. It creates the upstream indexes transactionally while the tables are empty.

For the future agent, give a dedicated trusted database login membership in the `inventory_checkpoint_writer` role. Keep the connection string in a backend secret. Connect with `search_path=inventory_checkpoints` so the saver’s unqualified queries use this schema. Use the deployed DDL and recorded versions for setup. Manage future checkpoint upgrades through reviewed migrations.

## Verify Stage 1

The [migration manifest](supabase/migration-versions.tsv) maps the deployed Supabase migration versions to their SQL files. The [workflow checks](supabase/tests/stage1.sql) and [security checks](supabase/tests/security.sql) are intended for a trusted database operator on the seeded demo. Both run in transactions and roll back. They cover fixture counts, all five scenarios, pricing, idempotency, rejection cases, clock and receipt behavior, RLS, grants, and indexes.

## Stage 2 Python tools

From the repository root on Python 3.12, install the pinned dependencies with
`python -m pip install -r requirements.txt`. Configure `SUPABASE_URL` and
`SUPABASE_KEY` as environment variables or Colab Secrets. Use the backend
service-role credential for this exercise and keep it in the trusted runtime.

A trusted notebook operator can configure `INVENTORY_ADMIN_DATABASE_URL` for the
selected project using the same secret mechanism. The operator connection needs
permission to run the private reset, clock, and receipt functions.

```python
from inventory_agent import InventoryService
from inventory_agent.notebook import advance_clock, receive_due, reset_scenario
from inventory_agent.tools import model_tools

run_id = reset_scenario("disruption")  # Restores the demo fixtures.
inventory = InventoryService.from_environment(run_id)
plan = inventory.plan_orders()       # Analysis only.
tools = model_tools(inventory)       # Typed tools for a later stage.
```

If you already have a run UUID, pass it to `InventoryService.from_environment`
to inspect that run. To process simulated arrivals, the operator explicitly calls
`advance_clock(run_id, days)` followed by `receive_due(run_id)`. Only the narrow
inventory RPCs are available through the service's model tool allowlist.

Demand uses the 90 calendar days immediately before the simulated date. Missing
days count as zero. The ID syntax is `SKU:YYYY-MM-DD` as returned by history.
Excluding an annotated daily aggregate removes both its exceptional and
ordinary sales and keeps the denominator at 90. Forecasts apply sent receipts
at the start of each day and carry unmet demand forward as a stock deficit.
An overdue sent receipt is treated as due today until the operator records it.

EOQ evaluates feasible rounded quantities within each price and freight band
using annual purchase, delivery, and holding costs. Basket estimates and
recommendations use the current snapshot. Draft creation reprices and
revalidates against the database. The planner ranks projected stockouts through
the deadline, compares supplier arrival and incremental basket cost, and
reduces quantities by packs when needed. It reports remaining delivery gaps.
The heuristic can miss combinations that require revisiting earlier choices.
The disruption lead override comes from the trusted scenario context. Free-form
supplier messages are untrusted text.

Run `python -m pytest -q` for unit tests. To include PostgreSQL integration
tests, explicitly set `TEST_DATABASE_URL` to a disposable, empty PostgreSQL
instance with a login that can apply the migrations and create test roles.
The test runner refuses databases with existing application objects. It leaves
the migrated schema in place, so use a fresh database for each run. The tests
cover SQL RPCs and transaction behavior directly. Python client serialization
and tool inputs are covered with a fake Supabase client.

## Stage 3 Colab agent

Open [inventory_agent_colab.ipynb](inventory_agent_colab.ipynb) in Google Colab.
Use a Python 3.12 runtime and grant the notebook access to five Colab Secrets
named `OPENAI_API_KEY`, `OPENAI_MODEL`, `SUPABASE_URL`, `SUPABASE_KEY`, and
`SUPABASE_DB_URI`. The database secret must be the selected project's SSL
**Session pooler** URI on port 5432. Its trusted login needs database operator
access and read/write privileges in the checkpoint schema. The notebook shows
each agent message, tool call, and tool result.

The preflight checks live tool-calling support with one small OpenAI request.
Run a scenario or restore a previously saved thread ID. Each reset starts a
new run with a new thread. A restored historical thread can be read after its
run has been reset, but inventory access requires the current run. If a turn
stops mid-run, inspect the saved transcript and the committed order outcomes
before deciding whether to retry. A tool error alone cannot confirm whether
an order action committed.

The graph uses the same 13 inventory tools, with order actions blocked in
analysis-only mode. An order-enabled turn is for explicit simulated
replenishment requests. The draft wrapper derives the request key from the
run and scenario:supplier, and checks existing orders before submitting.
The scenario outcomes, including logged evidence, can be checked independently
in the notebook. No real messages are sent to suppliers.

Regenerate the standalone notebook after changing source or dependencies with
`python scripts/build_colab.py`. Run `python scripts/build_colab.py --check` to
check synchronization. The tests execute inline code in an isolated Python
interpreter and exercise same-thread recovery using a second PostgreSQL
connection when an empty `TEST_DATABASE_URL` is configured.

## Stage 4 scenario runs

The [Stage 4 guide](docs/stage4.md) has the five scenario prompts, acceptance
checks, discussion questions, setup and troubleshooting, and observed local run
results. Use one notebook per project at a time. Reset and start a fresh thread
before each scenario, and record the committed outcomes before resetting again.

**Live model testing is outstanding for all five scenarios.** The recorded
results come from local deterministic tool and PostgreSQL tests. The live
Colab preflight, scenario traces, and session-pooler reconnection still
need to be verified with your configured Colab Secrets.
