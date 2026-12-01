"""RSYNC_SIZE sizes an install for its machine, the same way in both installers.

One table, `size_values`, holds every value that scales with the machine --
memory ceilings, JVM heaps, Redis maxmemory, Postgres max_connections and
shared_buffers, each service's Postgres pool cap -- in three columns: small,
medium, large. install.sh writes the picked column into the Docker `.env`;
install-k8s.sh writes the part of it that differs from medium into
size.generated.yaml, layered between values.generated.yaml and
RSYNC_EXTRA_VALUES. What has to hold, and what each case here pins:

  1. The two installers carry the SAME table. A row changed in one only is a
     Docker install and a Kubernetes install that size the same machine apart.
  2. medium is what runs with no installer at all: every sized variable is a
     `${VAR:-<medium>}` in docker-compose.quickstart.yml, and every sized chart
     value in values.yaml is the medium column (two documented exceptions).
  3. Every size is internally sane: a JVM heap at most half its container's
     ceiling, Redis maxmemory at most two thirds of its own, shared_buffers
     inside Postgres's limit, and the pool caps plus ~20 for llm-service, psql
     and the superuser inside max_connections.
  4. A size reaches the pods: each value is read off the rendered chart, not
     off the file the installer wrote.
  5. install.sh's choice: auto from what Docker reports, a recorded size kept,
     custom and a hand-edited .env left alone, a typo refused.
  6. install-k8s.sh's auto choice from the measured free capacity.

The real e2-standard-2 reading as small is pinned next to the capacity check it
depends on, in test_install_k8s_defaults_work.py.
"""

import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest
import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_install_k8s_defaults_work as k8s  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[2]
INSTALL_SH = REPO / "install.sh"
INSTALL_K8S = REPO / "install-k8s.sh"
COMPOSE = REPO / "docker-compose.quickstart.yml"
VALUES = REPO / "deploy" / "helm" / "rsync-ai" / "values.yaml"
BASH = shutil.which("bash") or "/bin/bash"
SIZES = ("small", "medium", "large")

# What llm-service, an operator's psql and Postgres's own reserved superuser slots
# take beyond the pool caps the table sets.
OUTSIDE_THE_POOLS = 20


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _function(script: pathlib.Path, name: str) -> str:
    """Lift a whole function out of an installer, brace to brace.

    Copying it here instead would guard a copy: the installer could lose the
    function and these cases would still pass.
    """
    out, capturing = [], False
    for line in script.read_text(encoding="utf-8").splitlines(keepends=True):
        if line.startswith(f"{name}()"):
            capturing = True
        if capturing:
            out.append(line)
            if line.rstrip() == "}":
                return "".join(out)
    raise AssertionError(f"{name}() not found in {script.name}")


def _bash(script: str, **env) -> subprocess.CompletedProcess:
    full_env = {k: v for k, v in os.environ.items() if not k.startswith("RSYNC_")}
    full_env.update({k: str(v) for k, v in env.items()})
    return subprocess.run(
        [BASH, "-c", script], env=full_env, capture_output=True, text=True, timeout=60
    )


def _table(script: pathlib.Path, size: str) -> dict:
    cp = _bash("set -euo pipefail\n" + _function(script, "size_values") + f"size_values {size}\n")
    assert cp.returncode == 0, cp.stderr
    rows = dict(line.split("=", 1) for line in cp.stdout.splitlines())
    assert rows, f"{script.name}: size_values {size} printed nothing"
    return rows


def _chart_lines(size: str) -> dict:
    body = _function(INSTALL_K8S, "size_values") + _function(INSTALL_K8S, "size_chart_lines")
    cp = _bash("set -euo pipefail\n" + body + f"size_chart_lines {size}\n")
    assert cp.returncode == 0, cp.stderr
    return dict(line.split("\t", 1) for line in cp.stdout.splitlines())


def _mib(value) -> int:
    """'1g' '1536m' '768M' '512mb' '128MB' '1Gi' '1536Mi' -> MiB."""
    m = re.fullmatch(r"(\d+)\s*(gi|mi|gb|mb|g|m)", str(value).strip().lower())
    assert m, f"not a memory size: {value!r}"
    n, unit = int(m.group(1)), m.group(2)
    return n * 1024 if unit.startswith("g") else n


def _heap_max(opts: str) -> int:
    m = re.search(r"-Xmx(\S+)", opts)
    assert m, f"no -Xmx in {opts!r}"
    return _mib(m.group(1))


# ---------------------------------------------------------------------------
# 1. one table, two copies
# ---------------------------------------------------------------------------


def test_both_installers_carry_the_same_size_table():
    docker, kube = _function(INSTALL_SH, "size_values"), _function(INSTALL_K8S, "size_values")
    assert docker == kube, "size_values() differs between install.sh and install-k8s.sh: change both"
    # and the copy is a real table, not two empty functions that agree
    for size in SIZES:
        assert len(_table(INSTALL_SH, size)) >= 20, size


def test_an_unknown_size_has_no_column():
    cp = _bash(_function(INSTALL_SH, "size_values") + "size_values huge\n")
    assert cp.returncode != 0 and cp.stdout == ""


# ---------------------------------------------------------------------------
# 2. medium is what runs with no installer
# ---------------------------------------------------------------------------


def test_every_sized_value_is_a_compose_default_equal_to_medium():
    compose = COMPOSE.read_text(encoding="utf-8")
    for var, medium in _table(INSTALL_SH, "medium").items():
        defaults = re.findall(r"\$\{" + re.escape(var) + r":-([^}]*)\}", compose)
        assert defaults, f"{var} is in the size table but docker-compose.quickstart.yml never reads it"
        assert set(defaults) == {medium}, f"{var}: compose defaults {defaults} != medium {medium}"
        # a bare ${VAR} or ${VAR:?} beside the defaulted one would run without the default
        bare = re.findall(r"\$\{" + re.escape(var) + r"(?![:\-])[^}]*\}|\$\{" + re.escape(var) + r":\?", compose)
        assert not bare, f"{var} is also read without its medium default: {bare}"


def test_the_charts_own_values_are_the_medium_column():
    """write_size_values writes only what differs from medium, so a chart default
    that drifted from the medium column would be what small or large silently get."""
    values = yaml.safe_load(VALUES.read_text(encoding="utf-8"))

    def at(path):
        cur = values
        for seg in path.split("."):
            cur = cur[seg]
        return cur

    # On Kubernetes a limit is a ceiling the node must honour; these two sit below
    # compose's on purpose, and small and medium keep them (install-k8s.sh says why).
    below_compose = {
        "kafka.resources.limits.memory": "1Gi",
        "connectors.cdc.kafkaConnect.resources.limits.memory": "1536Mi",
    }
    # Unset here means Postgres's own default, which is the medium column. Medium's
    # max_connections (120) is above that default, so values.yaml sets it.
    postgres_default = {"postgresql.sharedBuffers": "128MB"}
    lines = _chart_lines("medium")
    assert set(below_compose) | set(postgres_default) | {"postgresql.maxConnections"} <= set(lines)
    for path, medium in lines.items():
        chart = at(path)
        if path in below_compose:
            assert chart == below_compose[path], f"{path} is {chart!r}; update this test and install-k8s.sh's note"
            assert _mib(chart) <= _mib(medium)
        elif path in postgres_default:
            assert chart == "", f"{path} is set in values.yaml: medium must not pass a server flag"
            assert medium == postgres_default[path]
        else:
            assert str(chart) == medium, f"values.yaml {path} = {chart!r}, medium column = {medium!r}"


# ---------------------------------------------------------------------------
# 3. every size is sane on its own terms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
def test_each_size_fits_inside_its_own_ceilings(size):
    t = _table(INSTALL_SH, size)
    for jvm in ("KAFKA", "CONNECT"):
        heap_max, heap_min, limit = (_mib(t[f"RSYNC_{jvm}_{k}"]) for k in ("HEAP_MAX", "HEAP_MIN", "MEM_LIMIT"))
        assert heap_min <= heap_max, f"{size}: {jvm} -Xms above -Xmx"
        # the rest is metaspace, direct buffers, threads and the page cache a broker lives on
        assert heap_max * 2 <= limit, f"{size}: {jvm} heap {heap_max} MiB is over half its {limit} MiB ceiling"
    redis_max, redis_limit = _mib(t["RSYNC_REDIS_MAXMEMORY"]), _mib(t["RSYNC_REDIS_MEM_LIMIT"])
    assert redis_max * 3 <= redis_limit * 2, f"{size}: Redis maxmemory leaves no room for its fork and buffers"
    assert _mib(t["RSYNC_POSTGRES_SHARED_BUFFERS"]) * 4 <= _mib(t["RSYNC_POSTGRES_MEM_LIMIT"]), size
    for idle, open_ in (
        ("APIGW_DB_MAX_IDLE_CONNS", "APIGW_DB_MAX_OPEN_CONNS"),
        ("ORCHESTRATOR_DB_MAX_IDLE_CONNS", "ORCHESTRATOR_DB_MAX_OPEN_CONNS"),
        ("ADAPTER_DB_MAX_IDLE_CONNS", "ADAPTER_DB_MAX_OPEN_CONNS"),
        ("SINK_DB_MAX_IDLE_CONNS", "SINK_DB_MAX_OPEN_CONNS"),
        ("TEMPORAL_SQL_MAX_IDLE_CONNS", "TEMPORAL_SQL_MAX_CONNS"),
        ("TEMPORAL_SQL_VIS_MAX_IDLE_CONNS", "TEMPORAL_SQL_VIS_MAX_CONNS"),
    ):
        assert int(t[idle]) <= int(t[open_]), f"{size}: {idle} above {open_}"


@pytest.mark.parametrize("size", SIZES)
def test_each_sizes_pools_fit_its_postgres_on_docker(size):
    """One container of each Go service; Temporal's four roles each open both pools."""
    t = _table(INSTALL_SH, size)
    go = sum(int(t[k]) for k in ("APIGW_DB_MAX_OPEN_CONNS", "ORCHESTRATOR_DB_MAX_OPEN_CONNS",
                                 "ADAPTER_DB_MAX_OPEN_CONNS", "SINK_DB_MAX_OPEN_CONNS"))
    temporal = 4 * (int(t["TEMPORAL_SQL_MAX_CONNS"]) + int(t["TEMPORAL_SQL_VIS_MAX_CONNS"]))
    budget = go + temporal + OUTSIDE_THE_POOLS
    assert budget <= int(t["RSYNC_POSTGRES_MAX_CONNECTIONS"]), (
        f"{size}: pools {go} + Temporal {temporal} + {OUTSIDE_THE_POOLS} = {budget} "
        f"> max_connections {t['RSYNC_POSTGRES_MAX_CONNECTIONS']}"
    )


def test_large_raises_and_small_lowers():
    small, medium, large = (_table(INSTALL_SH, s) for s in SIZES)
    assert _mib(small["RSYNC_ORCHESTRATOR_MEM_LIMIT"]) < _mib(medium["RSYNC_ORCHESTRATOR_MEM_LIMIT"]) < _mib(
        large["RSYNC_ORCHESTRATOR_MEM_LIMIT"]
    )
    for var in medium:
        to_mib = _mib if var.endswith(("_LIMIT", "_HEAP_MIN", "_HEAP_MAX", "_MAXMEMORY", "_SHARED_BUFFERS")) else int
        assert to_mib(small[var]) <= to_mib(medium[var]) <= to_mib(large[var]), var


# ---------------------------------------------------------------------------
# 4 + 6. install-k8s.sh: the size reaches the pods
# ---------------------------------------------------------------------------


def _containers(docs) -> dict:
    out = {}
    for d in docs:
        if d["kind"] in ("Deployment", "StatefulSet"):
            for c in d["spec"]["template"]["spec"]["containers"]:
                out[c["name"]] = c
    return out


def _env(container) -> dict:
    return {e["name"]: e.get("value") for e in container.get("env", [])}


def _replicas(docs, name) -> int:
    d = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == name)
    return d["spec"].get("replicas", 1)


def _metadata_postgres(docs) -> dict:
    """The metadata Postgres's container. The demo warehouse's is also named
    `postgres`, so _containers() alone could hand back either."""
    sts = next(d for d in docs if d["kind"] == "StatefulSet" and d["metadata"]["name"] == "rsync-ai-postgres")
    return next(c for c in sts["spec"]["template"]["spec"]["containers"] if c["name"] == "postgres")


def _size_file(tmp_path) -> pathlib.Path:
    return tmp_path / "inst" / "size.generated.yaml"


def _render_only(tmp_path, size):
    env, log = k8s._fake_cluster(tmp_path)
    cp = k8s._run(tmp_path, "--render-only", RSYNC_SIZE=size, **env)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert not any(l.startswith("kubectl") for l in log.read_text().splitlines()), "render-only touched a cluster"
    return cp


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize("size", SIZES)
def test_each_size_reaches_the_rendered_pods(tmp_path, size):
    cp = _render_only(tmp_path, size)
    assert f"Size: {size} (RSYNC_SIZE)" in cp.stdout, cp.stdout
    t = _table(INSTALL_K8S, size)
    docs = k8s._render(tmp_path, _size_file(tmp_path))
    c = _containers(docs)

    assert _mib(c["orchestrator"]["resources"]["limits"]["memory"]) == _mib(t["RSYNC_ORCHESTRATOR_MEM_LIMIT"])
    assert _mib(_metadata_postgres(docs)["resources"]["limits"]["memory"]) == _mib(t["RSYNC_POSTGRES_MEM_LIMIT"])
    assert _mib(c["redis"]["resources"]["limits"]["memory"]) == _mib(t["RSYNC_REDIS_MEM_LIMIT"])
    redis_cmd = " ".join(c["redis"].get("command", []) + c["redis"].get("args", []))
    assert re.search(r'--maxmemory "?' + re.escape(t["RSYNC_REDIS_MAXMEMORY"]) + r'"?\s', redis_cmd), redis_cmd

    pools = {
        ("api-gateway", "DB_MAX_OPEN_CONNS"): "APIGW_DB_MAX_OPEN_CONNS",
        ("api-gateway", "DB_MAX_IDLE_CONNS"): "APIGW_DB_MAX_IDLE_CONNS",
        ("orchestrator", "DB_MAX_OPEN_CONNS"): "ORCHESTRATOR_DB_MAX_OPEN_CONNS",
        ("orchestrator", "DB_MAX_IDLE_CONNS"): "ORCHESTRATOR_DB_MAX_IDLE_CONNS",
        ("temporal-adapter", "POSTGRES_MAX_OPEN_CONNS"): "ADAPTER_DB_MAX_OPEN_CONNS",
        ("temporal-adapter", "POSTGRES_MAX_IDLE_CONNS"): "ADAPTER_DB_MAX_IDLE_CONNS",
        ("kafka-mcp-sink", "DB_MAX_OPEN_CONNS"): "SINK_DB_MAX_OPEN_CONNS",
        ("kafka-mcp-sink", "DB_MAX_IDLE_CONNS"): "SINK_DB_MAX_IDLE_CONNS",
        ("temporal", "SQL_MAX_CONNS"): "TEMPORAL_SQL_MAX_CONNS",
        ("temporal", "SQL_MAX_IDLE_CONNS"): "TEMPORAL_SQL_MAX_IDLE_CONNS",
        ("temporal", "SQL_VIS_MAX_CONNS"): "TEMPORAL_SQL_VIS_MAX_CONNS",
        ("temporal", "SQL_VIS_MAX_IDLE_CONNS"): "TEMPORAL_SQL_VIS_MAX_IDLE_CONNS",
    }
    for (container, env_var), row in pools.items():
        assert _env(c[container]).get(env_var) == t[row], f"{size}: {container} {env_var}"

    # Every size passes max_connections (medium's 120 is the chart's own value);
    # only large changes shared_buffers from Postgres's default.
    pg_args = _metadata_postgres(docs).get("args", [])
    expected = ["-c", f"max_connections={t['RSYNC_POSTGRES_MAX_CONNECTIONS']}"]
    if size == "large":
        expected += ["-c", f"shared_buffers={t['RSYNC_POSTGRES_SHARED_BUFFERS']}"]
    assert pg_args == expected, f"{size}: {pg_args}"

    # The JVMs: large raises both ceilings and heaps; small and medium keep the chart's
    # ceilings (below compose's), and each heap stays at most half its pod's ceiling.
    for name, row in (("kafka", "KAFKA"), ("kafka-connect", "CONNECT")):
        heap = _env(c[name])["KAFKA_HEAP_OPTS"]
        assert f"-Xmx{t[f'RSYNC_{row}_HEAP_MAX']} " in heap, heap
        limit = _mib(c[name]["resources"]["limits"]["memory"])
        if size == "large":
            assert limit == _mib(t[f"RSYNC_{row}_MEM_LIMIT"]), name
        assert _heap_max(heap) * 2 <= limit, f"{size}: {name} heap over half its {limit} MiB limit"

    # a size changes ceilings, never what the scheduler is asked for
    medium_requests = {n: x["resources"].get("requests") for n, x in _containers(k8s._render(tmp_path)).items()}
    for name, container in c.items():
        if size == "small" and name == "orchestrator":
            continue  # the single-replica rung's 100m, pinned below
        assert container["resources"].get("requests") == medium_requests[name], f"{size} changed {name}'s requests"


# Every workload that opens a pool on the metadata Postgres. llm-service has none
# and is inside OUTSIDE_THE_POOLS.
_POOLED_WORKLOADS = {
    "rsync-ai-api-gateway", "rsync-ai-orchestrator", "rsync-ai-temporal-adapter",
    "rsync-ai-kafka-mcp-sink", "rsync-ai-temporal",
}
_TEMPORAL_ROLES = 4  # auto-setup runs four roles in one process; each opens both pools
_POSTGRES_DEFAULT_MAX_CONNECTIONS = 100  # what the server runs with no -c max_connections


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize("size", SIZES)
def test_each_sizes_pools_fit_its_postgres_on_kubernetes(tmp_path, size):
    """Counted off the rendered chart, each pool times its workload's replicas.

    The Docker count above assumes one container of each; the chart runs two
    api-gateway replicas at medium and large, so the same caps need more
    connections here. One running CDC sink, as on Docker."""
    _render_only(tmp_path, size)
    docs = k8s._render(tmp_path, _size_file(tmp_path))
    pools, counted = 0, {}
    for d in docs:
        if d["kind"] not in ("Deployment", "StatefulSet"):
            continue
        replicas = d["spec"].get("replicas", 1)
        for container in d["spec"]["template"]["spec"]["containers"]:
            env = _env(container)
            per_pod = sum(int(env[k]) for k in ("DB_MAX_OPEN_CONNS", "POSTGRES_MAX_OPEN_CONNS") if env.get(k))
            if env.get("SQL_MAX_CONNS"):
                per_pod += _TEMPORAL_ROLES * (int(env["SQL_MAX_CONNS"]) + int(env["SQL_VIS_MAX_CONNS"]))
            if per_pod:
                pools += replicas * per_pod
                counted[d["metadata"]["name"]] = f"{replicas}x{per_pod}"
    # a renamed pool variable would drop its term and pass on a smaller sum
    assert _POOLED_WORKLOADS <= set(counted), f"{size}: pools not found for {_POOLED_WORKLOADS - set(counted)}"

    args = _metadata_postgres(docs).get("args", [])
    flags = [a.split("=", 1)[1] for a in args if a.startswith("max_connections=")]
    max_connections = int(flags[0]) if flags else _POSTGRES_DEFAULT_MAX_CONNECTIONS
    budget = pools + OUTSIDE_THE_POOLS
    assert budget <= max_connections, (
        f"{size}: pools {pools} ({counted}) + {OUTSIDE_THE_POOLS} = {budget} > max_connections {max_connections}"
    )


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_small_is_single_replica_even_when_rendered_without_a_cluster(tmp_path):
    _render_only(tmp_path, "small")
    docs = k8s._render(tmp_path, _size_file(tmp_path))
    assert _replicas(docs, "rsync-ai-api-gateway") == 1
    assert _replicas(docs, "rsync-ai-frontend") == 1
    orch = _containers(docs)["orchestrator"]
    assert orch["resources"]["requests"]["cpu"] == k8s._script_var("TIGHT_ORCHESTRATOR_CPU")


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize("size", ("medium", "custom"))
def test_medium_and_custom_write_no_values(tmp_path, size):
    cp = _render_only(tmp_path, size)
    assert yaml.safe_load(_size_file(tmp_path).read_text()) == {}
    if size == "custom":
        assert "Size: custom" in cp.stdout, cp.stdout
    docs = k8s._render(tmp_path, _size_file(tmp_path))
    assert _replicas(docs, "rsync-ai-api-gateway") == 2  # the chart's own


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_an_unknown_size_is_refused_before_anything_is_written(tmp_path):
    env, _ = k8s._fake_cluster(tmp_path)
    cp = k8s._run(tmp_path, "--render-only", RSYNC_SIZE="huge", **env)
    assert cp.returncode != 0
    assert "RSYNC_SIZE must be auto, small, medium, large or custom (got 'huge')" in cp.stdout + cp.stderr
    assert not _size_file(tmp_path).exists()


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_render_only_auto_is_medium(tmp_path):
    cp = _render_only(tmp_path, "auto")
    assert "Size: medium (auto; no cluster capacity was read)" in cp.stdout, cp.stdout
    assert yaml.safe_load(_size_file(tmp_path).read_text()) == {}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_auto_on_a_roomy_cluster_is_large_and_extra_values_still_win(tmp_path):
    """The default fake cluster, two 32 GiB / 8 vCPU nodes: room to spare after the
    defaults. RSYNC_EXTRA_VALUES is layered after the size file, so it wins."""
    extra = tmp_path / "mine.yaml"
    extra.write_text("orchestrator:\n  resources:\n    limits:\n      memory: 3Gi\n")
    env, log = k8s._fake_cluster(tmp_path)
    cp = k8s._run(tmp_path, "--no-port-forward", RSYNC_EXTRA_VALUES=extra, **env)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "Size: large (auto" in cp.stdout, cp.stdout
    upgrade = next(l for l in log.read_text().splitlines() if l.startswith("helm upgrade"))
    inst = tmp_path / "inst"
    assert f"-f {inst}/values.generated.yaml -f {inst}/size.generated.yaml -f {extra}" in upgrade, upgrade
    assert yaml.safe_load(_size_file(tmp_path).read_text())["orchestrator"]["resources"]["limits"]["memory"] == "4Gi"
    docs = k8s._render(tmp_path, _size_file(tmp_path), extra)
    assert _containers(docs)["orchestrator"]["resources"]["limits"]["memory"] == "3Gi"
    # auto is re-picked on every run, never recorded
    assert "RSYNC_SIZE" not in k8s._dotenv(tmp_path)


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_auto_on_a_gke_e2_standard_4_is_medium(tmp_path):
    """Room for the defaults, not for large: 12 GiB free is under large's 24 GiB."""
    env, _ = k8s._fake_cluster(
        tmp_path, FAKE_NODES=k8s._nodes(*k8s.E2_STANDARD_4), FAKE_PODS=k8s.GKE_SYSTEM_PODS
    )
    cp = k8s._run(tmp_path, "--no-port-forward", **env)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "Size: medium (auto" in cp.stdout, cp.stdout
    assert yaml.safe_load(_size_file(tmp_path).read_text()) == {}


# ---------------------------------------------------------------------------
# 5. install.sh: what it writes into the .env
# ---------------------------------------------------------------------------


def _size_constants() -> str:
    text = INSTALL_SH.read_text(encoding="utf-8")
    lines = re.findall(r"^SIZE_[A-Z_]+=\d+$", text, re.M)
    assert len(lines) == 4, f"install.sh's SIZE_* thresholds moved: {lines}"
    return "\n".join(lines) + "\n"


def _apply_size(tmp_path, env_text="", **env):
    """install.sh's apply_size with the functions it calls, lifted from the script;
    Docker and getconf answer from FAKE_DOCKER_INFO / FAKE_NPROC."""
    (tmp_path / ".env").write_text(env_text)
    script = (
        "set -euo pipefail\n"
        "info()  { printf 'INFO %s\\n' \"$*\"; }\n"
        "warn()  { printf 'WARN %s\\n' \"$*\"; }\n"
        "error() { printf 'ERROR %s\\n' \"$*\" >&2; }\n"
        "docker()  { [[ -n \"${FAKE_DOCKER_INFO:-}\" ]] || return 1; printf '%s\\n' \"$FAKE_DOCKER_INFO\"; }\n"
        "getconf() { [[ -n \"${FAKE_NPROC:-}\" ]] || return 1; printf '%s\\n' \"$FAKE_NPROC\"; }\n"
        f"INSTALL_DIR={tmp_path}\nENV_FILE=.env\n"
        "DETECTED_RAM_GB=${FAKE_RAM_GB:-0}\n"
        + _size_constants()
        + "".join(_function(INSTALL_SH, f) for f in ("env_value", "set_env_value", "size_values", "detect_size", "apply_size"))
        + "apply_size\n"
    )
    cp = _bash(script, **env)
    return cp, (tmp_path / ".env").read_text()


def _dotenv(text) -> dict:
    out = {}
    for line in text.splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


GIB = 1024**3


@pytest.mark.parametrize(
    "docker_info, expected",
    [
        (f"2 {8 * GIB}", "small"),  # the 2 vCPU / 8 GB target
        (f"8 {8 * GIB}", "small"),  # many CPUs, little memory: memory decides
        (f"4 {16 * GIB}", "medium"),
        (f"8 {32 * GIB}", "large"),
        (f"16 {28 * GIB}", "medium"),  # under large's memory floor
    ],
)
def test_auto_sizes_from_what_docker_reports(tmp_path, docker_info, expected):
    cp, text = _apply_size(tmp_path, "JWT_SECRET=x\n", FAKE_DOCKER_INFO=docker_info)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    env = _dotenv(text)
    assert env["RSYNC_SIZE"] == "auto"  # recorded as auto: the next run picks again
    assert {k: env[k] for k in _table(INSTALL_SH, expected)} == _table(INSTALL_SH, expected)
    assert f"Server size: {expected} (auto; Docker sees" in cp.stdout, cp.stdout
    assert env["JWT_SECRET"] == "x"


def test_without_docker_info_it_reads_the_host(tmp_path):
    cp, text = _apply_size(tmp_path, "", FAKE_NPROC="16", FAKE_RAM_GB="64")
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert _dotenv(text)["RSYNC_ORCHESTRATOR_MEM_LIMIT"] == _table(INSTALL_SH, "large")["RSYNC_ORCHESTRATOR_MEM_LIMIT"]


@pytest.mark.parametrize("size", SIZES)
def test_an_explicit_size_is_written_and_recorded(tmp_path, size):
    cp, text = _apply_size(tmp_path, "", RSYNC_SIZE=size.upper(), FAKE_DOCKER_INFO=f"2 {8 * GIB}")
    assert cp.returncode == 0, cp.stdout + cp.stderr
    env = _dotenv(text)
    assert env["RSYNC_SIZE"] == size
    assert {k: env[k] for k in _table(INSTALL_SH, size)} == _table(INSTALL_SH, size)
    assert f"Server size: {size} (RSYNC_SIZE; this machine reads as small" in cp.stdout, cp.stdout
    # each knob once, the explanation once, and a re-run changes nothing
    assert all(text.count(f"\n{k}=") == 1 for k in _table(INSTALL_SH, size)), text
    (tmp_path / ".env").write_text(text)
    cp2, text2 = _apply_size(tmp_path, text, FAKE_DOCKER_INFO=f"2 {8 * GIB}")
    assert cp2.returncode == 0, cp2.stderr
    assert text2 == text, "a re-run with the size recorded rewrote the .env"
    assert text2.count("# ── Server size") == 1


def test_a_recorded_size_outlives_a_different_machine(tmp_path):
    _, text = _apply_size(tmp_path, "", RSYNC_SIZE="large", FAKE_DOCKER_INFO=f"8 {32 * GIB}")
    cp, text = _apply_size(tmp_path, text, FAKE_DOCKER_INFO=f"2 {8 * GIB}")
    assert cp.returncode == 0, cp.stderr
    assert _dotenv(text)["RSYNC_ORCHESTRATOR_MEM_LIMIT"] == _table(INSTALL_SH, "large")["RSYNC_ORCHESTRATOR_MEM_LIMIT"]
    # and RSYNC_SIZE on the command line replaces it
    cp, text = _apply_size(tmp_path, text, RSYNC_SIZE="small", FAKE_DOCKER_INFO=f"2 {8 * GIB}")
    env = _dotenv(text)
    assert env["RSYNC_SIZE"] == "small"
    assert env["RSYNC_ORCHESTRATOR_MEM_LIMIT"] == _table(INSTALL_SH, "small")["RSYNC_ORCHESTRATOR_MEM_LIMIT"]


def test_custom_writes_no_sized_value(tmp_path):
    cp, text = _apply_size(tmp_path, "APIGW_DB_MAX_OPEN_CONNS=15\n", RSYNC_SIZE="custom", FAKE_DOCKER_INFO=f"8 {32 * GIB}")
    assert cp.returncode == 0, cp.stderr
    env = _dotenv(text)
    assert env["RSYNC_SIZE"] == "custom"
    assert env["APIGW_DB_MAX_OPEN_CONNS"] == "15"
    assert not set(_table(INSTALL_SH, "medium")) - {"APIGW_DB_MAX_OPEN_CONNS"} & env.keys(), env
    assert "Server size: custom" in cp.stdout


def test_a_hand_edited_env_from_before_sizes_is_kept(tmp_path):
    """An upgrade from a release without RSYNC_SIZE, whose operator had tuned a pool:
    the re-run must not overwrite the tuning with a size it never asked for."""
    cp, text = _apply_size(tmp_path, "ORCHESTRATOR_DB_MAX_OPEN_CONNS=30\n", FAKE_DOCKER_INFO=f"2 {8 * GIB}")
    assert cp.returncode == 0, cp.stderr
    env = _dotenv(text)
    assert env["RSYNC_SIZE"] == "custom"
    assert env["ORCHESTRATOR_DB_MAX_OPEN_CONNS"] == "30"
    assert "ORCHESTRATOR_DB_MAX_OPEN_CONNS is already set in the .env" in cp.stdout, cp.stdout
    assert "RSYNC_SIZE=auto bash install.sh" in cp.stdout
    # asking for a size explicitly is how the operator opts back in
    cp, text = _apply_size(tmp_path, text, RSYNC_SIZE="auto", FAKE_DOCKER_INFO=f"2 {8 * GIB}")
    assert _dotenv(text)["ORCHESTRATOR_DB_MAX_OPEN_CONNS"] == _table(INSTALL_SH, "small")["ORCHESTRATOR_DB_MAX_OPEN_CONNS"]


@pytest.mark.parametrize("where", ("environment", "env file"))
def test_an_unknown_size_is_refused(tmp_path, where):
    kwargs = {"RSYNC_SIZE": "huge"} if where == "environment" else {}
    env_text = "RSYNC_SIZE=huge\n" if where == "env file" else ""
    cp, text = _apply_size(tmp_path, env_text, FAKE_DOCKER_INFO=f"2 {8 * GIB}", **kwargs)
    assert cp.returncode == 1
    assert "RSYNC_SIZE=huge is not a size: use small, medium, large, auto or custom." in cp.stderr
    assert "RSYNC_ORCHESTRATOR_MEM_LIMIT" not in text
