"""
Tests for ConnectorVersionManager

Validates:
1. Saving artifacts to versions/<version>/
2. Atomic promotion to latest.json
3. No root copies — artifacts live only under versions/<cv>/
4. Version bump behavior
"""

import json
from pathlib import Path

from deployment.version_manager import ConnectorVersionManager


def test_versioned_save_and_promote(tmp_path: Path):
    vm = ConnectorVersionManager(connectors_base_path=str(tmp_path))

    name = "unit_test_connector"
    artifacts = {
        "connector.py": "# unit test connector\n",
        "metadata.json": json.dumps({"name": "Unit Test", "connector_type": "unit-test", "version": "v1.0.0"}, indent=2),
        "requirements.txt": "requests\n",
        "Dockerfile": "FROM python:3.11-slim\n",
        "__init__.py": "",
    }

    v1 = vm.calculate_next_version(name)
    assert v1 == "v1.0.0"

    version_path = vm.save_to_versioned_path(name, v1, artifacts)
    assert version_path.exists()
    assert (version_path / "connector.py").exists()
    assert (version_path / "metadata.json").exists()

    ok = vm.promote_to_latest(name, v1, changes=["Initial version"], validation_passed=True)
    assert ok

    latest_path = vm.get_latest_json_path(name)
    assert latest_path.exists()
    latest = json.loads(latest_path.read_text())
    assert latest["current_version"] == v1
    assert v1 in latest["all_versions"]
    assert v1 in latest["changelog"]
    assert latest["changelog"][v1]["validation_passed"] is True

    # No root copies: artifacts live ONLY under versions/<cv>/. The connector
    # root holds the latest.json pointer and the versions/ tree — nothing else.
    # (The old _sync_top_level_files root-copy mechanism was removed.)
    root = vm.get_connector_path(name)
    assert latest_path == root / "latest.json"
    assert not (root / "connector.py").exists()
    assert not (root / "metadata.json").exists()
    assert not (root / "requirements.txt").exists()

    # Next version bumps patch
    v2 = vm.calculate_next_version(name)
    assert v2 == "v1.0.1"


def test_no_promote_when_validation_fails(tmp_path: Path):
    vm = ConnectorVersionManager(connectors_base_path=str(tmp_path))

    name = "unit_test_connector_no_promote"
    artifacts = {
        "connector.py": "# unit test connector\n",
        "metadata.json": json.dumps({"name": "Unit Test", "connector_type": "unit-test", "version": "v1.0.0"}, indent=2),
        "requirements.txt": "requests\n",
        "Dockerfile": "FROM python:3.11-slim\n",
        "__init__.py": "",
    }

    v1 = vm.calculate_next_version(name)
    assert v1 == "v1.0.0"

    version_path = vm.save_to_versioned_path(name, v1, artifacts)
    assert version_path.exists()

    ok = vm.promote_to_latest(name, v1, changes=["Should not promote"], validation_passed=False)
    assert ok is False

    # latest.json must NOT be created/updated
    latest_path = vm.get_latest_json_path(name)
    assert not latest_path.exists()

