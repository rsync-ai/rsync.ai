"""An install.sh upgrade left the connector containers rsync.ai starts on demand on
the old version (KI-DOCKER-UPGRADE-KEEPS-OLD-CONNECTORS).

Measured on the v0.3.1 VM, 2026-12-03: after install.sh moved a v0.3.0 install to
v0.3.1, every compose service was a minute old, but the postgresql, mysql, mongodb,
aws-s3 and sample-data connector containers were 23-28 hours old, still running
v0.3.0 code. They are not compose services: the connector-deployer starts them, under
the compose project label rsync-ai-mcp, the first time a pipeline needs one. `up -d`
never sees them, and the orchestrator reuses any running one, so the deployer's
"rebuild when the build context changed" check is never reached.

The class: anything rsync.ai starts outside the compose model outlives an upgrade.
The fix removes those containers before `up -d`, so each is recreated from the new
version on next use. The cases run the installer's own function, lifted out of
install.sh, against a fake `docker` that logs its calls.
"""

import os
import stat
import subprocess

REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
INSTALL_SH = os.path.join(REPO_ROOT, "install.sh")

# Both labels every on-demand connector carries (connector-deployer dockerx.go
# discoveryLabels; llm-service docker_builder.py). Both, so a compose service of the
# install itself can never match.
FILTERS = ["label=com.docker.compose.project=rsync-ai-mcp", "label=mcp.managed=true"]


def _read_install_sh():
    with open(INSTALL_SH) as fh:
        return fh.read()


def _function_body(name):
    """Lift a whole function out of install.sh, brace to brace."""
    out, capturing = [], False
    for line in _read_install_sh().splitlines(keepends=True):
        if line.startswith(f"{name}()"):
            capturing = True
        if capturing:
            out.append(line)
            if line.rstrip() == "}":
                return "".join(out)
    raise AssertionError(
        f"{name}() not found in install.sh -- an upgrade keeps the old connector "
        "containers (KI-DOCKER-UPGRADE-KEEPS-OLD-CONNECTORS)"
    )


def _run(tmp_path, ids="", rm_fails=False):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "docker.calls"
    fake = bindir / "docker"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'if [[ "$1" == ps ]]; then printf "%s" "$FAKE_IDS"; exit 0; fi\n'
        f'if [[ "$1" == rm ]]; then exit {1 if rm_fails else 0}; fi\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        'info(){ echo "INFO $*"; }\nwarn(){ echo "WARN $*"; }\n'
        + _function_body("remove_on_demand_connectors")
        + "remove_on_demand_connectors\necho DONE\n"
    )
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_IDS=ids)
    res = subprocess.run(["bash", str(harness)], capture_output=True, text=True, env=env, timeout=30)
    calls = log.read_text().splitlines() if log.exists() else []
    return res, calls


def test_upgrade_removes_the_on_demand_connector_containers(tmp_path):
    res, calls = _run(tmp_path, ids="a1b2c3\nd4e5f6\n")
    assert res.returncode == 0, res.stderr
    ps = [c for c in calls if c.startswith("ps ")]
    assert ps, f"never listed the connector containers: {calls}"
    for f in FILTERS:
        assert f in ps[0], f"the listing must filter on {f}: {ps[0]}"
    assert "-aq" in ps[0].split(), f"list stopped ones too, so none is left behind: {ps[0]}"
    assert "rm -fv a1b2c3 d4e5f6" in calls, calls
    assert "2 connector container" in res.stdout, res.stdout


def test_no_connector_containers_means_no_rm(tmp_path):
    res, calls = _run(tmp_path, ids="")
    assert res.returncode == 0, res.stderr
    assert [c for c in calls if c.startswith("ps ")], calls
    assert not [c for c in calls if c.startswith("rm")], f"removed something on a clean host: {calls}"


def test_a_failed_remove_warns_and_lets_the_install_go_on(tmp_path):
    res, calls = _run(tmp_path, ids="a1b2c3\n", rm_fails=True)
    assert res.returncode == 0, res.stderr
    assert "DONE" in res.stdout, "a failed remove must not stop the upgrade"
    assert "WARN" in res.stdout and "docker rm -fv" in res.stdout, res.stdout


def test_start_stack_removes_them_before_up(tmp_path):
    body = _function_body("start_stack")
    rm_at = body.find("remove_on_demand_connectors")
    up_at = body.find("up -d --remove-orphans")
    assert up_at >= 0, "start_stack no longer runs `up -d`; this guard is anchored to it"
    assert rm_at >= 0, "start_stack does not remove the on-demand connector containers"
    assert rm_at < up_at, (
        "remove them before `up -d`: after it, the new orchestrator can already "
        "have reused an old one"
    )
