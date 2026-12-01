"""Every long-running service in a stack's own compose file comes back after a crash.

Bug class: a long-running service with no `restart:` key stays down after any crash
-- an OOM kill, a segfault, a Docker Desktop restart -- until somebody notices.
Compose's default is `restart: "no"`, so leaving the key out is a choice to stay down.

It happened on 2026-11-11: the bundled Kafka was OOM-killed (exit 137) at 10:47 UTC while
CI jobs on the same Docker VM rebuilt their own stacks, and it stayed down for a day.
Both scheduled NSE syncs then failed with "no data reached the destination lane". The
base file gave 13 services no restart policy -- kafka, postgres, temporal and redis among
them -- while docker-compose.prod.yml and docker-compose.quickstart.yml already gave each
one `unless-stopped`. A stack started from the base file alone (local dev, the CI
isolation stack, anyone running `docker compose up`) had none of that.

The rule, for every file a stack can run without a production override:
  * every service states `restart:` -- leaving it out is not allowed;
  * a one-shot job (ONE_SHOT below) says `restart: "no"`, because a finished bootstrap
    job that Compose restarts re-runs forever;
  * every other service says `unless-stopped` or `always`. `unless-stopped` still
    honours `docker stop`, which is what scripts/prod-teardown-pipelines.sh uses.

Overlay files (byo-*, e2e, ci-isolate, observability, ollama, ...) are not checked: a
service there that leaves `restart:` out inherits the base file's value.
"""

import os

import pytest
import yaml

REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))

# Stack files that define their services in full. prod/staging/oss are overrides that
# also use the `!override` tag, which yaml.safe_load cannot read; they inherit from here.
STACK_FILES = (
    "docker-compose.yml",
    "docker-compose.quickstart.yml",
    "docker-compose.mcp.yml",
)

# Bootstrap jobs that run once and exit 0. Adding a new one is a deliberate choice:
# put its name here and give it `restart: "no"`.
ONE_SHOT = frozenset(
    {
        "kafka-init",
        "minio-lifecycle-init",
        "blob-staging-init",
        "connector-fs-init",
        "minio-init",
        "connector-seed",
    }
)

COMES_BACK = frozenset({"unless-stopped", "always"})


def _services(name):
    with open(os.path.join(REPO_ROOT, name)) as fh:
        return yaml.safe_load(fh)["services"]


def _restart(body):
    value = (body or {}).get("restart")
    # Compose reads YAML 1.2, where a bare `no` is the string "no"; PyYAML reads 1.1,
    # where it is False. Both mean the same thing to Compose.
    return "no" if value is False else value


@pytest.mark.parametrize("compose_file", STACK_FILES)
def test_every_service_states_a_restart_policy(compose_file):
    unset = sorted(n for n, b in _services(compose_file).items() if _restart(b) is None)
    assert not unset, (
        f"{compose_file}: these services have no `restart:` key, so after an OOM kill or "
        f"any other crash they stay down until somebody notices: {unset}. Give a "
        f"long-running service `restart: unless-stopped`; a one-shot job gets "
        f'`restart: "no"` and its name in ONE_SHOT in this test.'
    )


@pytest.mark.parametrize("compose_file", STACK_FILES)
def test_long_running_services_come_back_and_one_shot_jobs_do_not(compose_file):
    wrong = []
    for name, body in _services(compose_file).items():
        policy = _restart(body)
        if policy is None:
            continue  # reported by test_every_service_states_a_restart_policy
        if name in ONE_SHOT:
            if policy != "no":
                wrong.append(f"{name}: one-shot job has restart={policy!r}, want 'no'")
        elif policy not in COMES_BACK:
            wrong.append(f"{name}: restart={policy!r}, want one of {sorted(COMES_BACK)}")
    assert not wrong, f"{compose_file}:\n  " + "\n  ".join(wrong)


def test_the_base_file_check_is_not_vacuous():
    # A floor and named controls, so a renamed `services:` key or a parse that returns
    # nothing cannot turn the two tests above into a pass over an empty list.
    services = _services("docker-compose.yml")
    long_running = {n for n in services if n not in ONE_SHOT}
    assert len(long_running) >= 20, sorted(long_running)
    for control in ("kafka", "postgres", "temporal", "redis", "api-gateway"):
        assert control in long_running, f"{control} missing from docker-compose.yml"
    one_shot_here = ONE_SHOT & set(services)
    assert {"kafka-init", "connector-fs-init"} <= one_shot_here, sorted(one_shot_here)
