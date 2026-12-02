import ast
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "inventory_agent_colab.ipynb"


def test_notebook_structure_and_source_sync():
    subprocess.run([sys.executable, str(ROOT / "scripts/build_colab.py"), "--check"], check=True)
    notebook = json.loads(NOTEBOOK.read_text())
    assert notebook["nbformat"] == 4
    assert len({cell["id"] for cell in notebook["cells"]}) == len(notebook["cells"])
    assert notebook["metadata"]["colab"] == {"provenance": []}
    for cell in notebook["cells"]:
        if cell["cell_type"] == "code":
            assert cell["outputs"] == [] and cell["execution_count"] is None
            tree = ast.parse("".join(cell["source"]))
            assert not any(
                isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("inventory_agent"))
                for node in ast.walk(tree)
            )


def test_inline_graph_without_local_modules(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", str(ROOT / "tests/check_inline_notebook.py"), str(NOTEBOOK)],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Tool call list_inventory" in result.stdout and "Tool result list_inventory" in result.stdout
    assert "Analysis complete" in result.stdout and "Draft reconciled" in result.stdout
