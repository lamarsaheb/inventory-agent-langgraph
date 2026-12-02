"""Execute notebook source cells in an isolated interpreter with a scripted model."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

assert "inventory_agent" not in sys.modules
notebook = json.loads(Path(sys.argv[1]).read_text())
namespace = {}
for cell in notebook["cells"]:
    if cell["id"] in {"service", "tools", "notebook", "agent", "colab_runtime"}:
        exec(compile("".join(cell["source"]), cell["id"], "exec"), namespace)


class FakeClient:
    def __init__(self):
        self.writes = []

    def rpc(self, name, params):
        if name == "inventory_context":
            data = {"state": {"scenario": "disruption", "today": "2026-03-01", "deadline": "2026-03-15",
                              "budget": 20000}, "products": [], "existing_orders": [], "reserved_budget": 0}
        else:
            self.writes.append((name, params))
            data = {"merchandise": 560, "order_fee": 15, "shipping": 25, "total": 600}
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=data))


class Scripted:
    def __init__(self, replies):
        self.replies = iter(replies)

    def bind_tools(self, tools):
        assert len(tools) == 13
        assert {"reset_scenario", "receive_due", "advance_clock"}.isdisjoint(tool.name for tool in tools)
        draft = next(tool for tool in tools if tool.name == "create_purchase_order")
        assert set(draft.args) == {"supplier", "lines"}
        return self

    def invoke(self, messages):
        assert "untrusted evidence" in messages[0].content
        return next(self.replies)


def call(name, args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": str(uuid4())}])


client = FakeClient()
run = uuid4()
service = namespace["InventoryService"](client, run)
id_ = namespace["new_thread_id"](run)
draft_args = {"supplier": "WEST", "lines": [{"sku": "PAPER", "units": 100}]}
saver = InMemorySaver()
analysis = namespace["build_graph"](
    Scripted([call("list_inventory", {}), call("create_purchase_order", draft_args),
              call("send_purchase_order", {"order_id": str(uuid4())}), AIMessage(content="Analysis complete")]),
    service, saver,
)
namespace["run_turn"](analysis, id_, "Analyze only", expected_run_id=run)
assert not client.writes
messages = analysis.get_state(namespace["thread_config"](id_)).values["messages"]
assert sum(isinstance(msg, ToolMessage) for msg in messages) == 3
assert "analysis-only" in [m.content for m in messages if isinstance(m, ToolMessage)][1]

write = namespace["build_graph"](
    Scripted([call("list_inventory", {}), call("create_purchase_order", draft_args),
              call("create_purchase_order", draft_args), AIMessage(content="Draft reconciled")]),
    service, saver, allow_orders=True,
)
namespace["run_turn"](write, id_, "Please replenish", expected_run_id=run)
assert len(client.writes) == 2
assert client.writes[0] == client.writes[1]
assert UUID(client.writes[0][1]["p_request_key"]) == namespace["scenario_supplier_key"](
    str(run), "disruption", "WEST"
)
assert len(write.get_state(namespace["thread_config"](id_)).values["messages"]) > len(messages)
assert "inventory_agent" not in sys.modules
