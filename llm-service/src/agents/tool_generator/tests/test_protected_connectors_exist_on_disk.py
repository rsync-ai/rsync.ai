"""Every connector the delete route refuses to remove exists in this repo.

THE BUG. ``_PROTECTED_CORE_CONNECTORS`` in service.py (and its Go twin
``protectedConnectorIDs`` in api-gateway connector_generator.go) kept pipedrive,
hubspot, slack, linear and metabase after #277 deleted those connectors. The Go
list refused to generate them as "a built-in connector" the catalog did not
show; this list would refuse to delete one a user generated.

The set is read from service.py's source, not imported: importing the service
binds ``agents``/``utils`` to the tool_generator directory (see conftest.py's
header). A name may match a connector's directory, id or alias
(notion -> notion-rest), as ``_build_connector_index`` matches them.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

SERVICE = Path(__file__).resolve().parents[1] / "service.py"
CONNECTORS = Path(__file__).resolve().parents[5] / "shared" / "mcp-connectors"


def _canonical(name: str) -> str:
    s = re.sub(r"[ _]", "-", name.strip().lower())
    s = re.sub(r"[^a-z0-9-]", "", s)
    return re.sub(r"-{2,}", "-", s).strip("-")


def _protected_ids() -> set[str]:
    for node in ast.parse(SERVICE.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_PROTECTED_CORE_CONNECTORS" for t in node.targets
        ):
            return set(ast.literal_eval(node.value))
    raise AssertionError("_PROTECTED_CORE_CONNECTORS not found in service.py")


def _names_on_disk() -> set[str]:
    names: set[str] = set()
    for tree in ("public", "internal"):
        for latest in (CONNECTORS / tree).rglob("latest.json"):
            if "versions" in latest.relative_to(CONNECTORS).parts:
                continue
            names.add(_canonical(latest.parent.name))
            version = json.loads(latest.read_text()).get("current_version")
            meta_path = latest.parent / "versions" / str(version) / "metadata.json"
            if not meta_path.is_file():
                continue
            meta = json.loads(meta_path.read_text())
            for key in ("id", "connector_type"):
                if isinstance(meta.get(key), str):
                    names.add(_canonical(meta[key]))
            names.update(_canonical(a) for a in meta.get("aliases") or [] if isinstance(a, str))
    return names


def test_every_protected_connector_exists_in_the_repo():
    protected = _protected_ids()
    on_disk = _names_on_disk()
    # Controls: the walk finds real connectors and not a made-up one, so the
    # check below can fail and can pass.
    assert {"github-rest", "kafka-mcp-sink"} <= on_disk, sorted(on_disk)
    assert "unit-test-fake-connector" not in on_disk
    assert len(protected) > 10

    missing = sorted(protected - on_disk)
    assert not missing, (
        f"reserved but no connector in shared/mcp-connectors: {missing}; drop them from "
        "_PROTECTED_CORE_CONNECTORS and api-gateway protectedConnectorIDs"
    )
