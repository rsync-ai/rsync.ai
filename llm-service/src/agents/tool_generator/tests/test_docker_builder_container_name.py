import os
import sys

# Add parent directory for imports (same convention as other tests in this package)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from deployment.docker_builder import DockerBuilder


def test_infer_connector_id_from_versioned_container_name():
    assert (
        DockerBuilder._infer_connector_id_from_container_name("rsync-ai-aws-s3-v1-0-2-mcp")
        == "aws-s3"
    )


def test_infer_connector_id_from_legacy_stable_container_name():
    assert DockerBuilder._infer_connector_id_from_container_name("rsync-ai-aws-s3-mcp") == "aws-s3"


def test_infer_connector_id_does_not_strip_ids_that_contain_dash_v():
    # Ensure we don't accidentally treat "-vault" as a version suffix.
    assert (
        DockerBuilder._infer_connector_id_from_container_name("rsync-ai-inventory-vault-mcp")
        == "inventory-vault"
    )


def test_infer_connector_id_passthrough_for_nonstandard_names():
    assert DockerBuilder._infer_connector_id_from_container_name("some-other-container") == "some-other-container"


