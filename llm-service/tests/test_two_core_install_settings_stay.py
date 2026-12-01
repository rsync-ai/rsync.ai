"""The settings that let an idle install sit on 2 vCPU / 8 GB stay where they are.

Measured on a 2 vCPU / 8 GB install (2026-11), four defaults took the idle stack's
CPU, partitions and connections, and each fix is a single setting nothing else
depends on -- so each can be lost to a tidy-up without any test failing:

  * Kafka's health check ran a JVM (kafka-topics.sh / kafka-broker-api-versions.sh)
    every 10s, ~4s of CPU a run: more than the idle broker. The chart runs it as the
    startup probe only; readiness and liveness are a TCP check. Compose runs it until
    it passes once per container start, then `nc -z`.
  * Redis had no maxmemory, so its only cap was the pod's memory limit and the OOM
    killer. The chart sets one; the policy stays noeviction (templates/infra/redis.yaml
    says why: correlation keys and claims must fail loudly, not vanish).
  * Kafka Connect created its offsets and status topics at its own defaults, 25 and 5
    partitions: with its 1-partition config topic, 31 of the 43 partitions on an idle
    install, for one worker.
  * Temporal auto-setup's SQL pools (20 / 10 per role per datastore, four roles) and
    the Go services' pools (25 open each) together allowed more connections than the
    shared Postgres's max_connections of 100.

This reads what the chart renders and what the compose files say, not values.yaml:
a template that stops reading a value loses the setting with values.yaml unchanged.
"""

import pathlib
import shutil
import subprocess

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
CHART = REPO / "deploy" / "helm" / "rsync-ai"

RENDER_FLAGS = [
    "--set", "secrets.jwtSecret=FAKEPLACEHOLDER",
    "--set", "secrets.encryptionKey=FAKEPLACEHOLDER",
    "--set", "secrets.postgresPassword=FAKEPLACEHOLDER",
    "--set", "secrets.minioAccessKey=FAKEPLACEHOLDER",
    "--set", "secrets.minioSecretKey=FAKEPLACEHOLDER",
    "--set", "frontend.publicUrl=https://app.example.com",
    "--set", "frontend.apiUrl=https://api.example.com",
    "--set", "connectors.fleet[0].id=postgresql",
    "--set", "connectors.fleet[0].version=v1.0.0",
    "--set", "connectors.fleet[0].image.repository=mcp-postgresql",
]

# The JVM-launching Kafka CLIs a probe or health check might call.
KAFKA_JVM_TOOLS = ("kafka-topics.sh", "kafka-broker-api-versions.sh", "kafka-metadata-quorum.sh")

CONNECT_PARTITIONS = {"CONNECT_OFFSET_STORAGE_PARTITIONS": "5", "CONNECT_STATUS_STORAGE_PARTITIONS": "1"}
TEMPORAL_POOL = ("SQL_MAX_CONNS", "SQL_MAX_IDLE_CONNS", "SQL_VIS_MAX_CONNS", "SQL_VIS_MAX_IDLE_CONNS")

# Every Go service on the shared Postgres, and the variables its binary reads for its
# pool cap. Unset, each falls back to 25 open (the sink to 10 per worker).
GO_POOLS = {
    "api-gateway": ("DB_MAX_OPEN_CONNS", "DB_MAX_IDLE_CONNS"),
    "orchestrator": ("DB_MAX_OPEN_CONNS", "DB_MAX_IDLE_CONNS"),
    "temporal-adapter": ("POSTGRES_MAX_OPEN_CONNS", "POSTGRES_MAX_IDLE_CONNS"),
    "kafka-mcp-sink": ("DB_MAX_OPEN_CONNS", "DB_MAX_IDLE_CONNS"),
}


# ── chart ───────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def chart():
    proc = subprocess.run(
        ["helm", "template", "r", str(CHART), *RENDER_FLAGS], capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, f"helm template failed:\n{proc.stderr[-3000:]}"
    workloads = {}
    for d in yaml.safe_load_all(proc.stdout):
        if d and d.get("kind") in ("Deployment", "StatefulSet"):
            for c in d["spec"]["template"]["spec"]["containers"]:
                workloads[c["name"]] = c
    # Armed: a render that names its containers differently must fail here, not
    # make every check below skip over nothing.
    missing = {"kafka", "redis", "kafka-connect", "temporal", *GO_POOLS} - set(workloads)
    assert not missing, f"the render has no container named {sorted(missing)}; this guard checks nothing for them"
    return workloads


def _env(container) -> dict:
    return {e["name"]: e.get("value") for e in container.get("env", []) if "value" in e}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_only_the_kafka_startup_probe_runs_a_jvm(chart):
    kafka = chart["kafka"]
    startup = str(kafka.get("startupProbe", {}).get("exec", {}))
    assert any(t in startup for t in KAFKA_JVM_TOOLS), (
        "the startup probe must still prove the broker answers its API: KRaft binds 9092 "
        "before it joins the quorum, so a port check alone passes too early"
    )
    for probe in ("readinessProbe", "livenessProbe"):
        body = kafka.get(probe)
        assert body is not None, f"kafka lost its {probe}"
        assert "tcpSocket" in body, (
            f"kafka's {probe} is {body}; anything but a TCP check runs every period for "
            "the pod's whole life, and a JVM CLI costs ~4s of CPU a run"
        )


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_redis_has_a_maxmemory_and_keeps_noeviction(chart):
    args = " ".join(chart["redis"].get("command", []) + chart["redis"].get("args", []))
    # Both branches (with and without a password) start redis-server.
    starts = args.count("exec redis-server")
    assert starts >= 1, f"no redis-server start found in {args!r}"
    assert args.count("--maxmemory ") == starts, f"a redis-server start has no --maxmemory: {args!r}"
    assert args.count("--maxmemory-policy noeviction") == starts, (
        f"a redis-server start lost noeviction: {args!r}. An evicting policy can drop a "
        "correlation request or a claim silently."
    )


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_connect_creates_small_offsets_and_status_topics(chart):
    env = _env(chart["kafka-connect"])
    for name, want in CONNECT_PARTITIONS.items():
        assert env.get(name) == want, f"kafka-connect {name}={env.get(name)!r}, want {want!r}"


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_temporal_and_every_go_service_cap_their_postgres_pool(chart):
    temporal = _env(chart["temporal"])
    for name in TEMPORAL_POOL:
        assert name in temporal, f"temporal has no {name}: auto-setup's default pools alone exceed max_connections"
    for container, names in GO_POOLS.items():
        env = _env(chart[container])
        for name in names:
            assert name in env and int(env[name]) > 0, f"{container} has no {name}; its binary falls back to its own default"


# ── compose ─────────────────────────────────────────────────────────────────

COMPOSE_FILES = ("docker-compose.yml", "docker-compose.quickstart.yml")


def _compose(name) -> dict:
    return yaml.safe_load((REPO / name).read_text())["services"]


def _compose_env(service) -> dict:
    env = service.get("environment") or {}
    if isinstance(env, list):
        env = dict(e.split("=", 1) for e in env if "=" in e)
    return {k: str(v) for k, v in env.items()}


@pytest.mark.parametrize("compose", COMPOSE_FILES)
def test_compose_runs_the_kafka_jvm_check_only_until_it_passes(compose):
    test = (_compose(compose)["kafka"].get("healthcheck") or {}).get("test")
    assert isinstance(test, list) and test[0] == "CMD-SHELL", f"{compose} kafka healthcheck is {test!r}"
    script = test[1]
    jvm = min((script.find(t) for t in KAFKA_JVM_TOOLS if t in script), default=-1)
    assert jvm >= 0, f"{compose}: the kafka healthcheck never proves the broker API: {script!r}"
    early = script[:jvm]
    assert "nc -z" in early and "exit 0" in early, (
        f"{compose}: the kafka healthcheck runs a JVM CLI on every check ({script!r}); it must "
        "return on the port check once the API has answered for this container start"
    )


@pytest.mark.parametrize("compose", COMPOSE_FILES)
def test_compose_connect_creates_small_offsets_and_status_topics(compose):
    env = _compose_env(_compose(compose)["kafka-connect"])
    for name, want in CONNECT_PARTITIONS.items():
        assert env.get(name) == want, f"{compose} kafka-connect {name}={env.get(name)!r}, want {want!r}"


def test_quickstart_caps_every_postgres_pool():
    services = _compose("docker-compose.quickstart.yml")
    temporal = _compose_env(services["temporal"])
    for name in TEMPORAL_POOL:
        assert name in temporal, f"quickstart temporal has no {name}"
    names = {"kafka-mcp-sink": "kafka-mcp-sink-mcp"}
    for container, env_names in GO_POOLS.items():
        env = _compose_env(services[names.get(container, container)])
        for name in env_names:
            assert name in env, f"quickstart {container} has no {name}; its binary falls back to its own default"
